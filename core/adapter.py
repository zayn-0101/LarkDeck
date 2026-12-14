"""LarkDeck —— 用「继承 + 覆盖」给官方飞书适配器换上卡片渲染。

架构（三句话）
--------------
1. Hermes 的 ``platform_registry`` 对同名平台是**最后写入者胜**。Hermes 0.21–0.23
   由 bundled 层提供 ``feishu``，Hermes 1.0 起改由官方 ``feishu`` 插件提供；
   larkdeck 的 manifest 让独立插件先加载，再注册同名平台，于是解析到的是我们的工厂。
2. 我们的工厂先向注册表问出**官方适配器的真实类**，然后用
   ``type("LarkDeckFeishuAdapter", (LarkDeckMixin, <官方类>), {})`` **直接构造**一个
   实例 —— 鉴权、WebSocket、长连接守护、媒体、重试、限流全都继承自官方类。
3. 于是只需要覆盖四处：``send`` / ``edit_message`` / ``send_clarify`` /
   ``_on_card_action_trigger``，其余全部继承。

为什么不用 ``instance.__class__ = 子类``
---------------------------------------
CPython 允许改 ``__class__`` 的前提之一是「新类的**直接基类链**与旧类一致」，不只是内存
布局一致。``type("X", (Mixin, FeishuAdapter), {})`` 的直接基类是 ``Mixin`` 而非
``FeishuAdapter``，赋值必抛 ``TypeError: object layout differs``。直接构造子类没有这个
约束。代价是首轮多造一个实例 —— 它的 ``__init__`` 只读配置、不建连接，无副作用。

按钮回调为什么能接上
--------------------
父类适配器在 ``_prepare_client()`` → ``_build_event_handler()`` 里用
``register_p2_card_action_trigger(self._on_card_action_trigger)`` 注册**绑定方法**
（0.21.1 实测：注册点写在 ``_build_event_handler``，由 ``_prepare_client`` 调用，
而 ``_prepare_client`` 又晚于我们构造实例的时机）。所以那一刻按 MRO 解析出的就是
本类的实现。若哪天父类改成在 ``__init__`` 里注册，这里就会静默失效，
``tests/check_override.py`` 专门盯着这一点。

为什么这么绕而**不** import 父类适配器模块
--------------------------------------
父类适配器所在目录名、包名、加载方式都可能随 Hermes 版本变（Hermes 0.21 的 Mac 路径是
``~/.hermes/hermes-agent/plugins/platforms/feishu/``，NAS 是
``/opt/hermes/plugins/platforms/feishu/``；Hermes 1.0+ 则是独立插件包）。从注册表里取「上一个工厂」是唯一
不依赖任何路径的接法 —— 也正因如此，Hermes 升级后本插件不需要重装、不需要重新注入。

流式链路（全部是官方公开契约，无源码改写）
------------------------------------------
``config.yaml`` 的 ``streaming.transport: edit`` 下，网关消费者走：
``send()`` 建首帧 → 反复 ``edit_message(finalize=False)`` → 末帧
``edit_message(finalize=True)``。``REQUIRES_EDIT_FINALIZE = True`` 告诉消费者
「末帧也要走 edit，不要另发一条新消息」—— 这正是「一张卡片原地流到最后」的关键。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
import unicodedata
from collections import deque
from types import SimpleNamespace
from typing import (Any, Deque, Dict, List, Mapping, NamedTuple, Optional, Sequence,
                    Tuple)

from . import cards as _cards
from . import cardview as _cardview
from . import compat as _compat
from . import context as _context
from . import hooks as _hooks
from . import i18n as _i18n
from . import panel as _panel

logger = logging.getLogger("larkdeck")

#: v0.7.0 P1 过渡：`EXTRA_SUBSCRIPTIONS`（目前只有 on_stream_end 对账观察）先注册、
#: 但不参与 `7/7` 自检计数；P2a 合并进 SUBSCRIPTIONS/OBSERVED_HOOKS 后本集合消失。
_HOOK_EXTRA_NAMES = frozenset(
    name for name, _ in (getattr(_hooks, "EXTRA_SUBSCRIPTIONS", ()) or ()))

PLATFORM_NAME = "feishu"
LABEL = "Feishu / Lark — LarkDeck cards"
ADAPTER_CLASS_NAME = "LarkDeckFeishuAdapter"

#: 卡片按钮 value 里的动作键；只认自己这一个，其余一律回落给内置实现。
ACTION_KEY = "larkdeck_action"
ACTION_CLARIFY = "clarify"

#: 核心在 clarify 边界写进正文的占位文案（`gateway/run_turn_runner.py` 的
#: `_close_native_stream_boundary("Clarify", "💬 等待你的选择...", reopen=True)`）。
#: 2026-09-24 用户截图反馈：选完之后主卡仍停在这行字 + 面板 `clarify · Running`。
#: 我们识别它并在结构化车道**不关流**（详情见 `_ld_stream_frame_structured_locked`），
#: 这样点击后能原地把正文/面板改成「已收到选择」，后续 delta 继续写同一张卡。
CLARIFY_BOUNDARY_TEXT = "💬 等待你的选择..."

#: 追踪中的卡片上限，防止长跑会话无限增长。
_MAX_TRACKED = 512

#: 为「中止重绘」保留正文的上限，**按 utf-8 字节**。
#:
#: ⚠️ 这里换过两次口径，每次都是被实测纠正的，记下来免得再想当然：
#:   1. 最初是「20000 **字符**、超了静默清空」⇒ 20500 个英文（20.5KB，卡片渲染正常）
#:      在 `/stop` 时**一次 patch 都不发**、零日志（第四路审计的阻断项）。
#:   2. 改成按字节、并写了句「超过卡片预算的正文本来就没卡了，所以是空集」——
#:      **这句是错的**（第六路审计用 `fit_reply_card` 实测证伪）：超 `CARD_BYTE_BUDGET`
#:      只是**我们自己**降载掉面板/页脚，**不是发不出去**；13300~20000 汉字（40~60KB）
#:      的卡照样发得出去（`--bytes` 实测：**128000 字节仍 `code=0`**，
#:      160000 才被拒：`230025 The length of the message content reaches its limit`）。
#:      也就是说「卡在、却存不下正文」的区间是**真实存在**的 —— 那种情况下中止时
#:      要么没有颜色、要么把正文抹掉，两者都不可接受。
#: 所以现在的口径是：**上限贴着飞书的硬上限**（128000 实测），留一点余量 ⇒
#: 「只要这张卡发得出去，它的正文就存得下」成立。内存靠 :data:`_MAX_TEXT_ENTRIES` 收。
#:
#: ⚠️ 第七路审计的阻断项：这里**曾经**还留着下面这句
#: ``_MAX_TRACKED_TEXT = _cards.CARD_BYTE_BUDGET``（第一版的老行，改造时忘了删）。
#: Python 后赋值覆盖前者 ⇒ 运行时实际是 40000，于是上面这整段修复**是死代码**：
#: 正文 40000~128000 字节、确实发得出去的卡，`/stop` 时一次 patch 都不发、不变色。
#: 更糟的是 `tests/test_units.py` 那条回归的 fixture 正好卡在 40000 上，所以它**当时的绿
#: 恰恰来自这行赋值**。教训：改常量口径必须 grep 全部同名赋值，且回归的 fixture
#: 要贴着**新**阈值写。现在只有一个定义处，`tests/test_units.py` 有一条形状断言守着。
#: 飞书卡片 JSON 的**实测硬上限** —— 单一事实来源在 `cards.py`（它决定 `status_shell`
#: 那一档要不要加），这里只引用，不再各写一份数字。
_FEISHU_CARD_BYTE_LIMIT = _cards.FEISHU_CARD_BYTE_LIMIT
#: 卡片 JSON 的固定开销（header/面板骨架/页脚…）实测 ≈426 字节，与正文长度无关。
#: 想保证「发得出去就存得下」，比的就是 `正文字节 + 固定开销 ≤ _FEISHU_CARD_BYTE_LIMIT`。
_CARD_BYTES_OVERHEAD = 1024
_MAX_TRACKED_TEXT = _FEISHU_CARD_BYTE_LIMIT - _CARD_BYTES_OVERHEAD

#: 最多让几个 chat 保留「中止重绘」用的正文（每个 ≤ :data:`_MAX_TRACKED_TEXT` 字节
#: ≈127KB）⇒ 内存上界 ≈2MB / 16 份。超出就清掉最久没用的那份（`last` 最小的）。
#: （口径按 utf-8 字节算；Python 的 str 每字符 2 字节，纯中文正文的实际堆占用比这个更大。）
_MAX_TEXT_ENTRIES = 16

#: 「明显没戏」的上界：超过它的正文连构造都不用试（一张卡绝不可能在 128000 字节内装下
#: 512KB 的正文）。**真正的判据是** :func:`_stop_redraw_would_paint` ——
#: `_MAX_TRACKED_TEXT` 只是它的**必要条件**，用它当充分条件会留下 86 字节宽的
#: 「留下了正文却画不上色」的带（第十路审计实测）。
_HOPELESS_BYTES = 512 * 1024

#: native 流式：并发回合上限 + 帧节流窗口（秒）。帧率过高会触发飞书限流，
#: 窗口内的中间帧直接跳过（返回 True 但不下发；下个 tick 文本变了会重试）。
#:
#: ``_STREAM_MIN_INTERVAL = 0.25`` **不是**瓶颈，所以别动它。2026-09-13 真机实测
#: （`tests/probe_render.py --rate-limit`，16 次连打一张探针卡）：
#:   * 单次 ``message.patch`` 的往返 **≈ 440~530ms**（偶发 1.5s）；
#:   * 16 次连打**没有一次被拒** —— 文档里的「单条消息 5 QPS」并不是硬拒绝。
#: 也就是说：**真正决定刷新密度的是 API 往返（≈0.5s/帧 ≈ 2 帧/秒）**，不是这个常量
#: （0.25s）。把它调小到 0 也不会更快 —— 串行 await 的往返摆在那里。
#: 想让观感更顺，唯一有效的杠杆是**客户端打字机**（``streaming_config``），
#: 它是客户端动画、与我们推帧的快慢无关；换 CardKit 传输（单卡 10 次/秒）也不能
#: 突破往返本身，收益有限而代价很大。
#: 硬调小的负面效果依旧成立：多出来的失败帧会走「一帧失败 → 本回合 native 被停用 →
#: 退化成多条纯文本」那条链（现在有 ``_TRANSIENT_BACKOFF`` 兜一层，但兜不等于鼓励）。
_MAX_STREAMS = 64
_STREAM_MIN_INTERVAL = 0.25

#: CardKit 的**写入预算**（`docs/internal/plans/plan-v1.md` 附录 B）：卡级上限按官方口径 **10 次/秒**，
#: 而帧节流窗口是 :data:`_STREAM_MIN_INTERVAL` ⇒ 每帧最多写
#: ``_CK_WRITES_PER_FRAME`` 次。**真实余量远大于此**（R0 真机实测 50 次/秒连打零失败），
#: 所以这个数不是「贴着上限走」，而是留了一倍以上的余量 —— 之所以还要这么省：
#: 一帧被拒（限流）就会让内核停用本回合的 native 流式 ⇒ 用户看到的不再是打字机。
#: 记账口径：一次 `card.batch_update`（承载面板 + 页脚）**算一次**，一次
#: `card_element.content`（正文）**算一次**（真机实测 batch 只占 1 个 sequence）。
#: ⚠️ 这是**逻辑写**的预算，不是 HTTP 调用数：撞限流时 `_ld_write_with_retry` 会把同一个请求
#: 重发（退避表 3 项 ⇒ 每次逻辑写最多 4 次尝试）⇒ **单帧最坏 = 2×4 + 预览 1 次 = 9 次调用 /
#: 退避睡眠 2.0s**（2026-09-14 更正：这里曾写「8 次 / ≈2.0s」= R7 之前的旧值，
#: 而 README/AGENTS 又写着把预览按 4 次算的「12 次」—— 两处都错，现已按 `retry=False` 统一）。
#: R7 的 **summary 进展**限频窗口（秒）：`card.settings` 会占**一个序号**、算**一次逻辑写**，
#: 所以绝不许每帧发（每帧 2 次已经是预算）。5 秒一次 ≈ 每 20 帧一次，平均远在预算内，
#: 峰值 3 次/帧也仍在卡级上限（10 次/秒）之内。它只影响**会话列表的预览文字**。
_CK_SUMMARY_INTERVAL = 5.0

_CK_WRITES_PER_SECOND = 10
_CK_WRITES_PER_FRAME = max(1, int(_CK_WRITES_PER_SECOND * _STREAM_MIN_INTERVAL))   # 0.25s ⇒ 2

#: **滑窗写入守卫**（R11-B1）的窗口长度（秒）—— 与「每卡 10 次/秒」同一时间单位。
_CK_WINDOW_SECONDS = 1.0
#: 窗口的容量上界（只关心最近 1 秒，多出来的条目没有任何用途）。
_CK_WINDOW_MAXLEN = 64


def _ck_window(state_ref: Dict[str, Any]) -> Deque[float]:
    """取（必要时建）**本回合**的写入滑窗（R11-B1）。

    ⚠️ **窗口挂在回合状态上，不是进程级共享盒子** —— 这条与 `docs/internal/plans/plan-r11.md` §3 里
    「共享盒子里的 `deque`」的原措辞**不同**，理由是实测出来的两条：
      * 飞书的口径是**每张卡** 10 次/秒 ⇒ 一个进程级窗口会把并发回合的写入**加在一起算**，
        两个长回合会让彼此的装饰互相饿死，而它们本来各有各的配额；
      * 进程级窗口还会让**测试按执行顺序漂移**：上一个用例的写入填满窗口之后，
        「这一帧写了几次 / 第 2 次写的是哪个元素」这类断言随顺序变化（实测：两条既有用例
        当场红，而它们与守卫毫无关系）—— 这正是 `docs/internal/lessons.md` 推论 28 的形态
        （时间派生的行为必须能被冻结或隔离）。
      * A0 那条纪律（进程内全局必须与它的守卫/兄弟容器同源）在这里**自动满足**：它根本不是
        全局的，而是随回合状态显式传递的（回合状态本身有上界 `_MAX_STREAMS`）。
    ⚠️ 这个窗口**当前在稳态下不可达**，而且这句话有两个**前提**（B1 审计逐一实验验证过）：
       * 帧节流 `_STREAM_MIN_INTERVAL = 0.25` 是**常量**（按时间算 ⇒ 成功帧 ≤4 帧/秒）；
       * 核心在一帧 definitive `False` 之后会**停用本回合的 native**
         （`gateway/stream_consumer_transport.py` 的 `_native_push`）⇒ 「失败风暴里疯狂重试到
         顶满窗口」这条路径在真机上走不通。
    两个前提任一变了，守卫就会**复活**（审计实测：反事实地让核心继续发帧，1 秒内就能顶满、
    让出 68 次装饰）—— 所以它不是死代码，而是一条**有前提的**余量闸门。
    ⚠️ 另外**「≈8.2 次/秒」是摊还均值，不是「任何 1 秒窗口都 ≤10」**：正文与预览**不查
    allow**（提交点与限频预览都不跳），所以记账口径下 1 秒窗口内理论上最多能记到 **12** 条
    （第 10 条被放行 + 正文 + 预览）。那是有意的取舍；文档不许把 8.2 写成硬上界。
    它同时是 Phase C（运行时 `card_element.create` 会把滑窗顶到 10–14 次/秒）的前置之一，
    ⚠️ **但单独一件不够**（B1 审计中-3）：守卫每帧最多让出一次装饰，≥2 次 create/帧 时
    正文与 create 都不跳 ⇒ 还得补上 plan-v1 §193 的另一半「**含创建的帧不发装饰 batch**」。
    所以测试必须**构造**出窗口被顶满的情形（不然它就是一段永远不执行的代码，本项目对
    「恒假门禁 / 死代码」有前科）。
    """
    win = state_ref.get("ck_window")
    if not isinstance(win, deque):
        win = deque(maxlen=_CK_WINDOW_MAXLEN)
        state_ref["ck_window"] = win
    return win


def _ck_window_prune(state_ref: Dict[str, Any], now: float) -> Deque[float]:
    """丢掉窗口里过期（早于 ``now - _CK_WINDOW_SECONDS``）的时刻。"""
    win = _ck_window(state_ref)
    floor = now - _CK_WINDOW_SECONDS
    while win and win[0] <= floor:
        win.popleft()
    return win


def _ck_window_allow(state_ref: Dict[str, Any], now: float) -> bool:
    """这一秒里**还容得下**一次逻辑写吗（只看不记 —— 记账在真的发出去之后，R11-B1）。

    ⚠️ 「只看不记」是有意的：把记账放在这里就等于把「打算写」记成「写了」，
    与 `ck_decor` 那条纪律（记账只在真的成功之后）是同一条理由。
    """
    return len(_ck_window_prune(state_ref, now)) < _CK_WRITES_PER_SECOND


def _ck_window_note(state_ref: Dict[str, Any], now: float) -> None:
    """把一次**真的发出去了**的逻辑写记进滑窗（R11-B1）。

    口径（三条，缺一条这个守卫就变成装饰品）：
      * 记的是**配额消耗**，不是账本上的「成功写卡」：调用发出去了就计（含限流重试与失败响应）——
        与 `/larkdeck status` 的「只统计真的写出去的动作」**故意不同**，两者回答的问题不同
        （那边答「卡片有没有长」，这边答「这一秒还欠飞书多少配额」）。
        ⚠️ 两处如实说明（B1 审计低-3）：① `reqs is None`（本机没有 CardKit SDK）那一支**什么都没发**
        却仍会被上层记一笔 —— 现实里不可达（没有 SDK 时 seed 帧早就失败退出），口径是尽力而为；
        ② `_ld_write_with_retry` **抛异常**时（真机上连接重置的常见形状，请求可能已经消耗配额）
        不会记 —— 方向**保守**（宁可少算一次，也不虚报余量）；
      * 只记**元素通道**的三类逻辑写（装饰 batch / 正文 content / 预览 settings）；
        建实体不在窗口里（它发生在卡存在之前，且是一次性动作，不属于「每帧累积」的量）；
      * 它**不是**硬限速器：正文（提交点）与预览都不跳过（见 `_ld_ck_apply` 里那段说明），
        所以窗口仍可能被正文顶破 —— 那是有意的取舍（宁可多花一次配额，也不能让卡片停在半截）。
    """
    _ck_window_prune(state_ref, now).append(now)


#: **R4 卡链**：一张卡装到硬上限的这个比例就**封卡**、另开一张（超长回答不再掉成纯文本）。
#:
#: 为什么不是 1.0：封卡那一段还要多带一行「（续下一条）」，而**新卡要一次写完剩余的整段**
#: （帧文本是累积全文）⇒ 两边都得留余量。取 0.5 时，前半段与后半段都装得下。
#: ⚠️ 量的是**卡片正文的 JSON 字节**（`_card_body_bytes`，与两道墙同源）—— 拿原始 utf-8
#: 字节估会低估（`"` `\` `\n` 在 JSON 里翻倍，R1 审计实测过 127000 → 227291）。
_CK_SPLIT_SEAL_RATIO = 0.5
#: 上面那个比例换算成**字节阈值**（帧路径每帧都要比一次，别在热路径里重复算）
_CK_SPLIT_SEAL_AT = int(_cards.FEISHU_CARD_BYTE_LIMIT * _CK_SPLIT_SEAL_RATIO)
#: 切完之后**尾巴**最多能占硬上限的比例 —— 超了说明这一帧的增量太大、单张新卡装不下
#: ⇒ fail-open 交核心回落（宁可这一次掉成纯文本，也不发一张必被飞书拒的卡）。
_CK_SPLIT_TAIL_RATIO = 0.9


def _ck_split_point(text: str, offset: int, *, seal_budget: int,
                    tail_budget: int) -> Optional[int]:
    """给「累积全文」挑一个**封卡切点** ``cut``（``offset < cut <= len(text)``）；挑不到返回 None。

    三条判据（顺序即优先级）：
      1. ``text[offset:cut]`` 的卡片正文 JSON 字节 ≤ ``seal_budget``（旧卡装得下这一段）；
      2. ``text[cut:]`` 的字节 ≤ ``tail_budget``（**新卡这一帧就要把它整段写进去**）；
      3. 尽量落在**换行**上、且**不切在代码围栏/行内代码中间** —— 切在围栏里会让两张卡各自的
         markdown 残缺（前半段围栏没闭合、后半段凭空多出一段代码）。若可行区间整段都在代码区里，
         退到**围栏起点**（把代码块整块留给新卡）；连那也不行时退回 ``best`` —— **宁可让第一张卡
         的代码块残缺，也不 fail-open**：内容一个字节都不能丢，残缺只是观感问题。

    为什么用**二分**：``_card_body_bytes(text[offset:offset+n])`` 对 n **单调不减**（每个字符至少
    贡献 1 字节，JSON 转义只会加不会减）⇒ 二分找最大可行前缀是精确的，不必逐字符试（那是 O(n²)，
    几十万字的回答会卡住事件循环）。
    ⚠️ 判据 2 **只会随 cut 变小而变差**（尾巴变长）⇒ 若「最大的可行 cut」都装不下尾巴，就没有
    任何切点可行（这一帧的增量确实太大）⇒ 返回 None 让调用方 fail-open。
    ⚠️ 下标一律是**全文绝对下标**：``best`` 是相对 ``offset`` 的字符数，回溯找换行前要换算 ——
    第一版拿相对下标去索引全文，切过一次卡（``offset > 0``）之后就会看错位置。
    """
    span = len(text) - offset
    if span <= 0:
        return None
    lo, hi, best = 1, span, 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if _card_body_bytes(text[offset:offset + mid]) <= seal_budget:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    if best <= 0:
        return None
    if best >= span:
        return None                       # 整段都装得下 ⇒ 没有可切的地方（调用方正常写卡）
    if _card_body_bytes(text[offset + best:]) > tail_budget:
        return None
    absolute = offset + best
    spans = _cards.code_spans(text)

    def _inside(index: int) -> bool:
        return any(start < index < end for start, end in spans)

    floor = absolute - max(1, int(best * 0.3))
    for index in range(absolute, floor, -1):
        if text[index - 1] != "\n" or _inside(index):
            continue
        return index                       # ① 换行 + 不在代码区：最理想的切点
    starts = [start for start, end in spans if start < absolute < end]
    if starts:
        candidate = min(starts)            # ② 整段都在代码区里 ⇒ 退到围栏起点，代码块整块给新卡
        if candidate > offset and _card_body_bytes(text[candidate:]) <= tail_budget:
            return candidate
    return absolute                        # ③ 兜底：仍在代码区里切（观感残缺 > 掉成纯文本）


#: 飞书的**瞬态**错误码 —— 命中就退避重试，而不是当成定义性失败。
#: 为什么这件事重要：一帧失败会被内核判成「本回合 native 不可用」
#: （``stream_consumer_transport.py`` 里定义性失败后置 ``_use_native_streaming = False``），
#: 之后本回合的输出改走 ``send()``，可能变成**多条纯文本消息**。而飞书的限流错误**不匹配**
#: 内核的 flood 启发式（错误被格式化成 ``[code] msg``，flood 只匹配
#: ``flood`` / ``retry after`` / ``rate``）⇒ 走硬失败分支、连自适应退避都不启动。
#: 所以退避得由我们自己在这一层做。
#: 码表（2026-09-13 审计更正，**以官方接口文档为准**）：
#:   * ``230020``   —— **`im.v1.message.patch` 官方错误码表里明写的频率限制**
#:     （"This operation triggers the frequency limit"）。这才是本路径最该兜住的那一个。
#:   * ``99991400`` —— 服务端**通用**错误码（不在 patch 的接口码表里）。飞书限频有时走
#:     网关层返回它，所以一并保留 —— 多一个码只会多一次幂等重试，代价可接受。
#:   * ``300309`` / ``300317`` —— **CardKit 专属码，当前路径上永远不会出现**（2026-09-13 真机实测：
#:     `im.v1.message.patch` **不是**飞书意义上的流式会话 —— 收尾帧之后再 patch 照样 `code=0`，
#:     所以这两个码在本插件的 patch 路径上没有触发条件）。它们的真实触发条件是
#:     「对 CardKit 卡片做完**整卡替换**（patch / card.update）后再写元素」⇒ `300309`，
#:     （2026-09-13 真机更正：**元素级**接口 `card_element.patch/create/update` 与
#:     `card.batch_update` 在流式期间可用、不关会话 —— 别再写成「任何结构性写入」）
#:     以及「用 settings 重开会话后序号没对齐」⇒ `300317`。
#:     放在这里是为将来可能的 CardKit 传输（见 docs/internal/plans/plan-6-effects.md 阶段 9）预先收口 ——
#:     多一个码只会多一次幂等重试，代价可接受。
_TRANSIENT_CODES = frozenset({230020, 99991400, 300309, 300317})

#: **撤回类**码（只可能在**整卡写入**时拿到 —— 元素写入对撤回无感，R0 的 P4 实测）：
#:   * ``230011``  —— `The message was withdrawn.`（真机实测：删掉消息后 `message.patch` 就报它）；
#:   * ``99992354`` —— 消息 id 不存在 / 非法（真机实测）。
#: 处置：标死 + 清追踪 + **绝不另建卡**（我们自己不补发；要不要补发由核心的 fail-open 决定）。
_WITHDRAWN_CODES = frozenset({230011, 99992354})

#: **卡级死法**（元素级写入拿到的、说明这张实体卡不能再走元素通道的码 ⇒ 转 patch 车道，
#: 用**同一张卡**继续）：
#:   * ``300309``  —— 流式会话已关闭（真机实测：整卡 patch / 显式关流式之后写元素就得它）；
#:   * ``300313``  —— 元素不存在（真机实测，msg 里点名 id）；
#:   * ``300317``  —— 序号冲突（跳号/撞号，真机实测）。
#: ⚠️ 转 patch 车道的**前提**是真机验过的：`message.patch` **能覆盖一张 CardKit 实体卡的消息**
#: （`probe_ck_stream_ops.py --lanes` 实测 `code=0`，且随后写元素得 `300309` ⇒ 会话确实被替换掉了）。
_CARD_DEATH_CODES = frozenset({300309, 300313, 300317})

#: **装饰通道**的卡级死法（比正文那组少一个 `300313`，差别是**有意的**，R5 审计高-1 的收口）：
#:   * `300309`（会话已关）/ `300317`（序号账本废了）⇒ 整条元素通道都不可用（正文那一次也一定会
#:     失败）⇒ **必须降级**，否则后续每帧都在往一个关掉的会话写正文，卡片静默冻住；
#:   * `300313`（元素不存在）⇒ **只是那一个装饰元素**在卡里没了（msg 会点名它），正文元素是另一个
#:     id、照样写得进去 ⇒ 只标死被点名的那个，**不降级**（保住打字机）。
_CARD_DEATH_DECOR_CODES = frozenset({300309, 300317})

#: 预加载提示删除的**重试上限**：超了就放弃（收尾整卡 patch 不含它 ⇒ 用户最终看不到），
#: 但要留一条 warning —— 无限重试等于每帧多一次 API 写，且「摘不掉」必须可诊断。
_CK_LOADING_MAX_TRIES = 3

#: ⚠️ **``200770`` 不属于上面任何一档**（2026-09-21 真机实测 + 探针复现，V4.1）：
#: ``code=200770 · msg='ErrMsg: this UUID has been recently consumed; '`` —— 含义是
#: **同一张卡上出现了两份 (seq, uuid) 相同、内容不同的写**。uuid 由 ``(card_id, seq)``
#: 推出（``ld-{card_id}-s{seq}``），所以这个码只可能来自**我们自己的并发算号**
#: （帧路径 + 工作心跳同时从一份 state 算 ``seq = _ck_seq + 1``）。
#: ⇒ 处置：**不降级**（卡是好的、正文通道不受影响）、按普通装饰失败留痕（带 msg）。
#: ⇒ 成因与收口见 `_ld_stream_frame_structured` 的 docstring（回合级写锁）。
#: 相关：两份写「同时在路上、序号先后到达」拿到的是 ``300317``（``sequence number
#: compare failed``），那个码**在** `_CARD_DEATH_DECOR_CODES` 里 ⇒ 同一把锁也是它的解药。

#: **写接口可以安全重试**的错误码：只有「服务端明确拒绝、什么都没执行」的频率限制类。
#: 为什么必须与 `_TRANSIENT_CODES` 分开：`300309`（流式会话已关闭）与 `300317`（序号不匹配）
#: 是**结构性状态**，把同一个请求原样重发**不可能成功** —— 重试只会白等 ~1 秒再 fail-open，
#: 所以它们属于「立刻回落」的那一类。
#: ⚠️ 上面那段注释写着这两个 CardKit 专属码是「为将来可能的 CardKit 传输预先收口」；
#: 2026-09-13 CardKit 成了**默认传输**，那个「将来」到了 —— 而元素写入路径此前
#: **一次都不重试**，等于那句收口一直是空的（第十二路审计）。
#: ⚠️ **容量到顶（`300305`/`300315`）也绝不在这张表里**（R11-B2）：它不是「服务端拒绝执行」，
#: 而是「这张卡装不下了」这种**确定性**状态，重发同一个请求必然同样失败。
_WRITE_RETRY_CODES = frozenset({230020, 99991400})

#: **元素容量到顶**的两个码（R11-B2）—— 处置是**确定性失败：不重试 + 留痕**。
#:   * ``300305`` —— 「element exceeds the limit」：建实体时**直接**回它（P7 实测，
#:     递归 200 收下、204 拒收）；
#:   * ``300315`` —— 运行时 ``card_element.create`` 被拒的**包装码**（B2 实测）：真原因
#:     在 msg 尾部的 ``code: NNNNNN`` 里（容量满是 `300305`，重复 id 是 `300301`）。
#:     ⇒ **只看外层码就会把「我们自己的 id 炒了」误判成「元素到顶」**，见
#:     `_CkResult.capacity_exceeded()`。
#: ⚠️ 正文列拿到它仍然是 **FATAL**（附录 A）：容量满意味着这张卡的正文元素写不进去，
#: 而卡片没有正文就没有意义 ⇒ fail-open 交核心回落。**不许**把它当成 `DEGRADE`
#: （`_CARD_DEATH_CODES`）—— patch 车道解决的是「会话被关 / 序号废了」，不是「这张卡满了」。
_CAPACITY_CODE = 300305
_CAPACITY_WRAPPER_CODE = 300315

#: 瞬态失败的退避间隔（秒）。**实测总代价约 1.0s**（0.101 + 0.302 + 0.602，四次调用）——
#: 核心的帧 pump 是串行 await，所以最坏情况就是「用户看到首字晚 1 秒」；`/stop` 路径上的
#: 重绘也走这个函数，同样最坏被挡 1s。审计判定这个代价可接受（不重试就是整回合掉 native，
#: 那比慢 1 秒糟得多），但**别再说「远小于内核容忍度」**：它就是 1 秒。
#: 取消语义实测正确：`asyncio.sleep` 期间 `task.cancel()` 会让 `CancelledError` 正常向外传播。
_TRANSIENT_BACKOFF = (0.1, 0.3, 0.6)

#: 流状态被判为「泄漏」的静默时长（秒）。必须取**小时级**：`last_at` 只在有正文帧时
#: 推进，一个长时间只跑工具的回合看起来会很陈旧，用分钟级阈值会把活跃回合踢掉、
#: 造成重复卡。这里只用来收「核心始终没发 finalize」的真正泄漏。
_STREAM_LEAK_SECONDS = 3600.0

#: V084 P2（C5）：**刚收尾**的卡还能暂存多久（秒）。收尾写了 ✅ 之后同一回合可能又继续
#: 干活（用户抱怨的 M5 场景），那份流状态要留一小会儿好让后续帧回到**同一张卡**；
#: 超过这个时长就丢掉（内存有上界）。取值要显著大于工具/上游心跳间隔。
_STREAM_FINALIZED_TTL_S = 1800.0

#: 暂存的「刚收尾的卡」最多留几条（超出按最旧淘汰）。
_MAX_FINALIZED = 32

#: 硬上限倍数：软上限只告警、不淘汰活跃流；到这个倍数才被迫淘汰（防内存）。
_STREAM_HARD_CAP_FACTOR = 4

#: V075 心跳合卡：
#: 专用心跳卡（无 active 主卡时的唯一一张）复用表 TTL / 容量上限；真实终态后的安静窗口，
#: 窗口内的在飞心跳不再补中间卡；心跳日志限流窗口。
_LD_HB_CARD_TTL_S = 6 * 3600.0
_LD_HB_CARD_MAX = 128
_LD_HB_FINAL_QUIET_S = 90.0
_LD_HB_LOG_INTERVAL_S = 30.0

#: V075 P2 加固：seed 后、`on_stream_start` 清空面板前的静默窗口。
#: 3s 插件心跳若在这段时间读 `_panel.snapshot()`，会把**上一回合**工具行写进新卡
#: （observed：seed 18:25:00，首个 API call/on_stream_start ≈18:25:08，3s tick 必然先到）。
#: 窗口内 tick/上游心跳都不写 panel；等 panel turn_id 变化/清空，或 TTL 兜底 fail-open。
_LD_PANEL_GATE_TTL_S = 30.0

#: V082：边界续写登记的兜底 TTL。**主判据不是时间而是 turn_id**（审批可能等很久，
#: 但同一个 turn 的 hook turn_id 不变）；只有 turn_id 两边都拿不到时它才独自兜底，
#: 所以给得宽松：6 小时足够覆盖任何「挂着等审批」的真实场景，又能让长跑进程不积累。
_LD_BOUNDARY_CARD_TTL_S = 6 * 3600.0

#: V075 心跳日志限流戳（`chat|reason` -> monotonic，有界清理）。
_LD_HB_LOGGED: Dict[str, float] = {}

#: ⚠️ 这里曾经有一个**猜**着做的「工具进度块不进正文 / 叙述归档」实现，**已作为安全修复移除**。
#:
#: 旧版用裸分隔符 ``"\n\n---\n"`` 判断核心有没有往帧里拼工具进度块，但核心的合成式是
#: ``gateway/stream_consumer.py`` 的
#: ``"\n\n---\n".join(p for p in (accumulated, progress) if p)`` —— **没有工具进度时，
#: 帧文本就是累积正文本身**。而 ``---`` 独占一行、前后空行，正是普通的 markdown 分隔线，
#: 模型随时会写。于是模型一写分隔线就被误判成进度块：归档点被推到分隔线处 → 之后每帧
#: 都算不出正文 → 卡片正文被刷空 → finalize 帧的 ``display or " "`` 让整条回答只剩一个空格。
#: 更致命的是核心侧对 finalize 是**乐观记账**（``stream_consumer_transport`` 按完整帧文本
#: 记录已送达，``delivered_final_matches`` 比对通过），核心认为送达成功、**不会再补发** ——
#: 这条回答就彻底没了，任何一层都不会报错。
#:
#: ⇒ 教训不是「不许剥」，而是「**判据必须有证据**」。R11-A7 重做了这件事，判据换成可以被
#: **证明**的形式（用户明确要求「一个核心配置都不动」⇒ 只能插件侧解决）：
#:
#:   * 核心那一段正文（``accumulated``）与我们从**公开钩子** ``on_stream_delta`` 收到的
#:     正文增量**同源**：``agent/stream_delivery.py`` 把**同一个 chunk** 既交给流式 consumers、
#:     又投给插件钩子队列（``_enqueue_stream_hook("on_stream_delta", delta=text, kind="text")``）；
#:   * 于是判据是：``帧文本 == 我们的累积全文 + "\n\n---\n" + 尾巴``
#:     ⇒ 那条尾巴**只可能**是核心叠加的工具进度块。
#:
#: 为什么这是**证明**而不是启发式：模型写下的每一个字节（**包括它自己写的 ``---``**）都在
#: 累积全文里，所以「累积之后的第一个字节是核心的分隔符」这件事，除了核心叠加没有别的来源。
#: 与旧版的关键差别：旧版把分隔符当**切点**（分隔符之前全算正文、之后全丢），新版把它当
#: **验证条件**（累积全文负责说「正文到哪为止」）。任何一个条件不成立就**原样渲染** ——
#: 代价只是这一次进度行可见（核心下一个正文增量到达时它也会自己清掉），绝不会吞正文。
_CORE_PROGRESS_SEP = "\n\n---\n"


#: Core appends its streaming cursor (default ``" ▉"``, ``gateway/config.py``) to the
#: whole composed frame.  It is not part of any progress line, so drop it before
#: shape matching or the last line never matches an exact tool-name suffix.
_CORE_PROGRESS_CURSOR = " ▉"

#: Core's ``_progress_emit`` de-duplicates consecutive identical lines by appending
#: ``" (×N)"`` to the **whole** line (``gateway/run_turn_runner.py``).
_CORE_PROGRESS_DEDUP_RE = re.compile(r"\s+\(×\d+\)\s*$")

#: ``{emoji} {rest}`` — the emoji must be a non-word symbol, otherwise the line is
#: ordinary prose/bullets (``1.``, ``-`` with no emoji token is rejected separately).
_CORE_PROGRESS_HEAD_RE = re.compile(r"^(\S+)\s+(.+)$")

#: Hermes 0.21.1 ``agent/display.py::_TOOL_VERBS`` (tool -> curated verb), in table
#: order.  It is kept as a **mapping** rather than a bare phrase list so a friendly
#: verb line is only accepted when the corresponding tool is present in the same
#: session's tool snapshot.  That is what makes ``⚙️ Reading hosts``
#: (``read_file`` preview is the basename, not a path) strippable while
#: ``📖 Reading list`` written by the model with no ``read_file`` running stays
#: fail-open (2026-09-18 audit A/F2).
_CORE_TOOL_VERBS: Dict[str, str] = {
    "web_search": "Searching the web",
    "web_extract": "Reading",
    "browser_navigate": "Browsing",
    "browser_click": "Clicking",
    "browser_type": "Typing",
    "read_file": "Reading",
    "write_file": "Writing",
    "patch": "Editing",
    "search_files": "Searching files",
    "terminal": "Running",
    "execute_code": "Running code",
    "image_generate": "Generating image",
    "video_generate": "Generating video",
    "text_to_speech": "Generating speech",
    "vision_analyze": "Looking at the image",
    "session_search": "Searching past sessions",
    "skill_view": "Reading skill",
    "skills_list": "Listing skills",
    "skill_manage": "Updating skill",
    "delegate_task": "Delegating",
    "cronjob_manage": "Scheduling",
    "clarify": "Asking",
    "memory": "Updating memory",
    "todo_list": "Updating tasks",
}
#: Distinct verb phrases in table order (same 23 values as core's table).
_CORE_PROGRESS_VERBS = tuple(dict.fromkeys(_CORE_TOOL_VERBS.values()))
#: Reverse index: verb phrase -> the tools whose curated label it is.
_VERB_TO_TOOLS: Dict[str, frozenset] = {
    phrase: frozenset(tool for tool, verb in _CORE_TOOL_VERBS.items() if verb == phrase)
    for phrase in _CORE_PROGRESS_VERBS
}

#: Core's long-running status overlay: ``⏳ Working — 9 min — iteration 29, …``.
_CORE_PROGRESS_STATUS = ("Working",)

#: Curated verbs whose connector is ``" for "`` (search-style phrasing).
_FOR_VERBS = frozenset({"Searching the web", "Searching files"})


#: 正文净化诊断日志的限流时间戳（每个 key 60 秒一条）。
#: 与项目其它诊断日志同纪律：F2 类形状持续 fail-open 时，长回合不能每帧打一条。
_BODY_DIAG_AT: Dict[str, float] = {}


def _log_body_diag_once(key: str, message: str, *args: Any) -> None:
    """正文净化诊断日志 60 秒一条（绝不让日志随帧数线性膨胀）。"""
    now = time.monotonic()
    if now - float(_BODY_DIAG_AT.get(key) or 0.0) < 60.0:
        return
    _BODY_DIAG_AT[key] = now
    logger.info(message, *args)


def _strip_core_progress_cursor(line: str) -> str:
    """Drop a trailing core cursor glyph from one line (shape check only)."""
    s = str(line or "")
    if s.endswith(_CORE_PROGRESS_CURSOR):
        return s[: -len(_CORE_PROGRESS_CURSOR)]
    return s.rstrip("\u2589\u2588\u258c\u2590")


def _is_core_progress_header(line: str, names: Any) -> bool:
    """One non-fence line: is it a core progress header rather than model prose?

    Recognised shapes (all produced by ``run_turn_runner._progress_build_message``):
      * ``{emoji} {running_tool_name}`` / ``…: "…"`` / ``…...`` / ``…(…)``;
      * ``{emoji} Searching the web for …`` — one of Core's curated verb phrases;
      * ``{emoji} custom_tool: "…"`` for a tool with no curated verb;
      * ``{emoji} Working — …`` — Core's long-running status overlay.

    The display token must start with a **non-ASCII** symbol: Core's emojis all do,
    while Markdown bullets/headings (``- item`` / ``# title`` / ``1. item``) start
    with ASCII punctuation or a digit and must stay fail-open.
    """
    s = _strip_core_progress_cursor(line).strip()
    if not s:
        return False
    s = _CORE_PROGRESS_DEDUP_RE.sub("", s).strip()
    match = _CORE_PROGRESS_HEAD_RE.match(s)
    if not match:
        return False
    head, rest = match.group(1), match.group(2).strip()
    # Emoji/pictograph only: category "S*" (So/Sk/…) rejects ASCII Markdown, CJK
    # prose (`执行 terminal: …`) and non-ASCII punctuation from being treated as core
    # overlays (2026-09-18 audit A/F4).  A custom ASCII tool emoji simply fails
    # open (progress stays visible), never swallows model text.
    if not head or not unicodedata.category(head[0]).startswith("S"):
        return False
    name_set = {str(name) for name in names if str(name)}
    for name in names:
        if rest == name or rest.startswith(name + ":") or rest.startswith(name + "..."):
            return True
        if rest.startswith(name + "("):
            return True
    for phrase in _CORE_PROGRESS_VERBS:
        # Cross-validate the friendly verb against the **same session's** tool
        # snapshot: ``Reading hosts`` strips only while ``read_file`` is present.
        if not (_VERB_TO_TOOLS.get(phrase, frozenset()) & name_set):
            continue
        if rest == phrase or rest.startswith(phrase + " ("):
            return True
        if phrase in _FOR_VERBS:
            # ``Searching the web for X`` — the connector is part of core's shape.
            if rest.startswith(phrase + " for "):
                return True
            continue
        if rest.startswith(phrase + " "):
            return True
    for phrase in _CORE_PROGRESS_STATUS:
        # Core's long-task line is ``⏳ Working — …``; plain ``Working on it``
        # (model prose with an emoji) must fail open.
        if rest.startswith(phrase + " —") or rest.startswith(phrase + " –"):
            return True
    return False


def _looks_like_core_progress_only(text: str, tools: Any = None,
                                  running: Any = None) -> bool:
    """True when an **empty-accumulated** frame is only core's tool progress block.

    Core's ``_compose_frame_content()`` joins ``(accumulated, progress)`` and drops
    empty parts.  With ``accumulated == ""`` the whole frame is the progress block,
    and that block is a **sequence** of lines: friendly verbs
    (``🔍 Searching the web for …`` / ``📄 Reading https://…``), generic lines
    (``⚙️ tool: "…"``), a status line (``⏳ Working — …``), and complete fenced
    terminal blocks (with or without the ``🖥 terminal`` header).  v0.6.1 only
    inspected the first line and therefore missed every multi-line frame — which is
    exactly the 2026-09-18 real-device screenshot.

    This remains a conservative shape check: every non-empty line must either be a
    progress header (tool-name / curated-verb / generic name shape) or belong to a
    closed fenced block.  ``tools`` must be non-empty and the frame must contain no
    ``_CORE_PROGRESS_SEP`` (a separator means real text is present and the normal
    prefix proof, not this helper, must decide).  Ambiguous prose fails open.

    A frame made of **bare fenced blocks only** (no explicit ``🖥 terminal`` header)
    is accepted only when ``running`` contains ``terminal``: model answers that start
    with a code block are otherwise indistinguishable from core's header-less
    consecutive terminal progress blocks.  Without that cross-check a single interim
    frame of the model's code would be blanked (finalize still never strips, so it is
    transient, but the user sees a flash).  ``running`` is normally the set of tool
    names whose panel status is still ``running``.
    """
    if not text or _CORE_PROGRESS_SEP in text:
        return False
    names = [str(item).strip() for item in (tools or []) if str(item).strip()]
    if not names:
        return False
    running_names = {str(item).strip() for item in (running or []) if str(item).strip()}
    lines = _strip_core_progress_cursor(text).splitlines()
    saw_progress = False
    saw_header = False
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            index += 1
            continue
        if line.startswith("```"):
            index += 1
            closed = False
            while index < len(lines):
                if lines[index].strip().startswith("```"):
                    closed = True
                    index += 1
                    break
                index += 1
            if not closed:
                return False
            saw_progress = True
            continue
        if not _is_core_progress_header(lines[index], names):
            return False
        saw_header = True
        saw_progress = True
        index += 1
    if not saw_progress:
        return False
    # Bare-fence-only frames need the running-terminal cross-check (see docstring).
    return saw_header or "terminal" in running_names


def _panel_tool_names(chat: str) -> Tuple[List[str], List[str]]:
    """这个 chat **正文累积选中的会话桶**里的工具名单：``(全部, 仍在 running 的)``。

    ⚠️ 必须走 ``_panel.answer_tools(chat)``，**不能**用 ``snapshot(chat)`` 的「最近活跃」
    桶：两者归属不一致时，拿别的会话的工具名单去判本会话的文本，会把真实正文当成核心
    进度（变异 ``CLS-37``）。

    这里**不吞异常**：取不到由调用方决定 fail-open（正文净化原样渲染、进度气泡判定按
    「不是气泡」处理）—— 两处都不能因为状态层异常而改动用户可见的文本。
    """
    tools: List[str] = []
    running: List[str] = []
    for item in _panel.answer_tools(chat):
        name = str(item.get("name") or "")
        if not name:
            continue
        tools.append(name)
        if str(item.get("status") or "") == "running":
            running.append(name)
    return tools, running


def _is_core_progress_bubble(chat_id: str, content: str) -> bool:
    """``send()`` 收到的这段文本，是不是**上游的工具进度气泡**（不是回合产出）。

    v0.7.15：审批/澄清边界会**关掉本回合的 native 流**，而核心的工具进度这时改走
    「进度气泡」通道（``gateway/run_turn_runner.py::send_progress_messages`` →
    ``_send_progress_text`` → ``adapter.send``）。那条 metadata 只装会话/线程路由
    （``ctx._progress_metadata``），**不带 ``_interim_send``** ⇒ ``_ld_send_is_turn``
    只认 ``_interim_send`` + 已知系统提示前缀，于是默认判它「是回合」⇒ 卡片正文变成
    ``💻 terminal`` + 围栏 + 命令（连续 terminal 时连头都不带），还带页脚与面板。

    真机证据（2026-10-03 23:58 用户按下审批之后）：
      ``23:59:27 pre_tool_call(terminal)`` → ``23:59:27 send 判定 turn=True keys=[]`` →
      ``23:59:28 出站=card … 前置="``` echo '== A. opencode_affinity 源码（看 H"``；
      ``00:00:19`` 同一条消息被 ``edit``（气泡的后续刷新），``00:03:51`` 再来一次。
      同一批工具行本来就在面板里（钩子 + 心跳）⇒ 这些消息是**纯重复**。

    判据复用正文净化那套形状检查 :func:`_looks_like_core_progress_only`：整段只能是
    进度头 + **闭合**围栏块，且「只有裸围栏块」时面板里必须确实有 ``terminal`` 在
    running。证明不了就返回 False（fail-open）：宁可多一张卡，也绝不吞模型正文。
    """
    if not str(content or "").strip():
        return False
    try:
        tools, running = _panel_tool_names(chat_id)
    except Exception:  # pragma: no cover - 防御性：状态层异常绝不能让正文被吞
        logger.debug("[larkdeck] 进度气泡判定取工具名单失败，按原样渲染", exc_info=True)
        return False
    return _looks_like_core_progress_only(content, tools, running)


def _strip_core_progress(text: str, accumulated: str, tool_pending: bool,
                         complete: bool, *, finalize: bool,
                         tools: Any = None, running: Any = None) -> str:
    """剥掉核心叠加在**帧尾**的工具进度块；证明不了就原样返回（fail-open）。

    五个条件缺一不可，各自对应一类「不能剥」的情形（每条都有对应变异，撤掉必红）：

    0. **``not finalize``：收尾帧一律不剥。** 这条最强，因为它是**证明**而不是启发式：
       核心的收尾帧发的是**纯累积正文** —— `gateway/stream_consumer.py` 里
       `display_text = self._accumulated` 之后，**只有 ``tick.is_interim``** 才走
       ``_compose_frame_content()`` 把工具进度块合成进去（``:791-798``）；而 finalize 发送点里
       **除了一处例外**，传的都是纯累积全文（``:486``/``:747``/``:781`` 的切片/``:834``/``:856``/
       ``:862``/``:912``）。⚠️ **那一处例外是审计实测抓出来的（2026-09-15）**：
       ``gateway/stream_consumer_transport.py:391`` —— 某一帧**确定性失败**之后、关流之前，
       核心会用**同一个 text** 再发一帧 ``finalize=True``，而那个 text 正是 interim 帧的合成结果
       （累积 + 分隔符 + 进度行 + 光标）。**所以「所有 finalize 帧都是纯累积」是假的** ——
       这条注释曾经这么写，被审计当场推翻（它用真核心驱动抓到了
       ``frame[3] finalize=True text='第一段正文。\n\n---\n⚙️ …▌'``）。
       代价如实登记：在那条路上，条件 0 会把**本该剥的进度行与光标留在收尾正文里**。
       这是**有意取舍**：可见的进度行（丑，但一个字都没丢）vs. 不可逆地吞掉模型正文
       （静默、无法恢复）。要做对需要**形状判据**（尾巴逐行符合核心进度行形状
       ``{emoji} {tool_name}: "{preview}"``，tool_name 用我们 ``pre_tool_call`` 见过的名字比对），
       **未做 —— 登记为已知缺口**，见 ``docs/internal/plans/plan-v1.md`` 附录 F。
       ⇒ 在**其余** finalize 帧上，「累积之后还有内容」仍然只可能是模型自己写的
       （**含它自己写的 ``---``**），核心那一帧根本没有进度块可剥。
       为什么非加不可：我们的累积来自**钩子队列**（异步投递），收尾帧完全可能**早于**最后一个
       正文增量到达我们这里 ⇒ 累积是一个**陈旧的完整前缀**（``complete`` 仍为真），条件 1/3/4
       全部成立 ⇒ 旧版会把它当成核心进度剥掉；而核心对 finalize 是**乐观记账**
       （``_record_turn_final_payload`` / ``delivered_final_matches``）⇒ 它认为送达成功、
       **不会再补发**，用户看到的正文被静默砍掉一截，任何一层都不报错（变异 ``R11-9``）。
       ⚠️ **残留（如实登记）**：同样的滞后在**中间帧**上仍可能剥掉模型的续写，但那只是**一帧**
       —— 累积追上之后下一帧就把整段渲染出来（自愈）。收尾帧没有「下一帧」，所以只有它必须挡。

    1. ``tool_pending``：自上次正文增量以来**有过工具事件**。核心的 ``_tool_progress_lines``
       只在有工具进度时被 append、在下一个正文增量时被 clear；没有工具事件却去剥，
       等于把「模型自己写的内容」当成核心加的（变异 ``R11-2``）。
    2. ``complete``：我们的累积没被上限冻结。**残缺的累积仍然可能是帧文本的前缀**，
       拿它当证据就会把「冻结点之后、核心分隔符之前」的那段正文吞掉（变异 ``R11-4``）。
    3. ``accumulated`` 非空且是帧文本的前缀 —— 归属错、回合错、核心换了累积
       （``_adopt_final_text`` 用权威终稿替换、或流式被重试取代）都会在这里对不上。
       若累积为空（模型还没写正文），核心的合成式会**只返回进度块**；此时只有形状
       明确指向运行中工具（``🖥 terminal`` / 裸围栏 / ``{emoji} {tool_name}:``）才
       剥成占位，其余一律 fail-open（唯一代价是那一帧短暂可见，下一帧自愈）。
    4. 尾巴**以分隔符开头、且分隔符之后还有内容**：核心的合成式在 ``progress`` 为空时
       **不会**留下裸分隔符，所以裸分隔符只能是模型写的（那时它已在 ``accumulated`` 里，
       条件 3 就把它挡住了）。要求「还有内容」是给这条再加一道锁。

    ⚠️ **只可能剥掉后缀**，这条性质是 R4 卡链的前提：``ck_offset`` 之类的偏移量都指向
    正文内部，剥后缀不会让任何偏移失效（变异 ``R11-3`` 把判据换成「按最后一个分隔符切」，
    那会连正文一起切掉）。

    ⚠️⚠️ **上面那句的「理由」曾经写错了**（2026-09-16 第四轮审计实测指出，已更正）。
    旧写法把这条性质归因于「我们只做后缀剥离」—— 那是**同义反复**，不是保证：
    `return accumulated` 只有在 **`accumulated` 真的是 `text` 的前缀**时才等于「剥后缀」。
    真正的保证来自**条件 ③ + 条件 ④ 合起来**：
    ``tail = text[len(accumulated):]`` 且 ``tail.startswith(SEP)`` ⇒
    ``text[:len(accumulated)] == text[:text.index(SEP)] == accumulated`` ⇒
    **`accumulated` 必然是 `text` 的前缀**（不是猜的，是那两条推出来的）。
    而这条又依赖一个**外部前提**：我们的累积与核心的累积**逐字节同源**
    （实测出处：`agent/stream_delivery.py:314` 把**同一个** ``text`` 既投给钩子又累加；
    `gateway/stream_consumer.py:243` 的 ``_accumulated`` **从不含**进度行）。
    ⇒ **这个前提现在有判据守着了**（2026-09-16 补；此前确实只有上面这段推理）：
    `tests/check_hooks.py` 的**前提核对**那一格**驱动核心真实的投递链路**
    （`_fire_stream_delta` → 核心自己 docstring 写明的 `consumer.on_delta` → `_drain_queue`
    → `_filter_and_accumulate` → `_append_accumulated`），断言「钩子收到的累积」与
    「核心 `_accumulated`」**逐字节相同**（以及帧的形状与剥离回环）。
    它守的是**外部前提**，所以**上游改了那几个形状时它会红并打印原因** —— 那是故意的。
    另一半（我们自己的性质）由 `test_units` 那条「**display 恒为帧文本的前缀**」守（带构造自证）；
    变异 `PA-1`（入账的 delta 被 `.strip()`）与 `PA-2`（正文仓库的按会话分桶被拆掉）各钉一处。
    ⚠️ 仍未覆盖：`run()` 自己的分支与传输层、回合边界的 `_adopt_final_text`
    （核心可能把 `_accumulated` **整段换成**权威终稿 ⇒ 两边分叉；失败方向是 **fail-open**，
    只会「不剥」，不会吞正文）—— 登记在 `docs/internal/plans/plan-v1.md` 附录 F。
    **改这一段时，上面那两条判据一起看。**
    """
    if finalize or not text or not tool_pending or not complete:
        return text
    if not accumulated.strip():
        # No **real** answer text yet ⇒ core's composed frame is the progress block.
        # Usually the empty accumulated part is dropped and the frame has no separator,
        # but core can hold whitespace-only text (e.g. a leading "\n" delta that the
        # scrubber kept), and then its composer emits `"\n\n---\n" + progress` — the
        # exact real-device frame of 2026-09-18 15:17 (leading rule + search lines +
        # terminal block).  Normalise away that whitespace-only prefix before the shape
        # check; if the prefix contains any non-whitespace (real model text) we fall
        # through to fail-open and never cut it off.
        candidate = text
        at = text.find(_CORE_PROGRESS_SEP)
        if at >= 0 and not text[:at].strip():
            candidate = text[at + len(_CORE_PROGRESS_SEP):]
        # Empty accumulated/text still means no answer: fail-open.  A leading
        # separator with an empty tail is not evidence of progress by itself.
        if candidate and _looks_like_core_progress_only(candidate, tools, running):
            return ""
        return text
    if not text.startswith(accumulated):
        return text
    tail = text[len(accumulated):]
    if not tail.startswith(_CORE_PROGRESS_SEP) or len(tail) <= len(_CORE_PROGRESS_SEP):
        return text
    return accumulated

_DEFAULTS: Dict[str, Any] = {
    "cards": True,            # 用卡片渲染回复
    "native_streaming": True, # 官方 native streaming：一回合一张卡（工具进度合入同卡）
    "clarify_cards": True,    # 澄清使用交互卡
    # 澄清卡方言：1.0（按钮 + 顶层 value，真机已跑通，可作为回退）/ 2.0（下拉 + 输入框 +
    # 组件级 behaviors）。**默认 2.0，2026-09-13 翻的**，两条前提都留了证据：
    # ① 真机点击到达并解析出 clarify id（`探针点击到达 ✅ tag=select_static` +
    # `澄清提交未生效（clarify=probe-c2）`）；② `check_clarify_e2e.py` 的 2.0 场景全绿。
    # 想回旧路径配 `clarify_dialect: "1.0"`（那条路仍可用、仍有测试锁形状）。见 AGENTS.md 不变量 5。
    "clarify_dialect": "2.0",
    #: 工具行图标形态：line（默认，官方线性图标做文本前缀——用户 2026-09-22 真机三臂选版）
    #: / emoji（2026-09-21 选的 emoji 内联，保留为可切换降级）
    "tool_row_icon": "line",
    #: native 流式帧走哪条传输：``"cardkit"``（**默认**，真打字机）/ ``"patch"``（旧路径）。
    #: 2026-09-13 真机实测 + **用户肉眼判定**：普通卡 + `message.patch` 只是「几个字几个字」地跳，
    #: CardKit 实体 + `card_element.content` 才是一个字一个字往外冒 ⇒ 默认翻成 cardkit。
    #: 翻之前两条前提都满足：① 第十一路对抗审计无阻断（序号 / 失败语义 / 孤儿实体都过了一遍，
    #: 它指出的三条门禁缺口已补齐）；② 真机 `tests/probe_render.py --cardkit-prod` 走**生产路径**
    #: 全绿（建实体 1 次 + 发实体卡 1 次 + 元素写入 6 次 + patch 收尾 1 次，全 `code=0`）。
    #: 任何一步失败（建实体 / 写元素 / 拿不到 SDK / 超预算）都 fail-open 返回 False，由核心回落
    #: edit/send —— 那不变量 2 照旧：宁可有一次「没有动画的卡」，也绝不丢消息。
    #: 想退回旧路径：配 `native_transport: "patch"`。
    "native_transport": "cardkit",
    # 「处理中」表情反应：Hermes 会在用户消息上打一个 Typing 表情、处理完撤掉 ——
    # 在飞书上这就相当于「输入提示」。流式卡片本身已是即时反馈，aiduPOP 把「无输入提示」
    # 列进了即时响应的观感。**默认保持 Hermes 的行为**（true）：它自己也并没有真的关
    # （抑制 wrapper 被注释掉了），关掉纯属观感偏好 —— 想关就设 false。
    "reactions": True,
    # 客户端打字机的逐字间隔（毫秒）。**只对流式帧有意义**：流式模式下我们推全文、
    # 平台自己算增量逐字渲染。默认 15（与 aiduPOP、hermes-fry-cards 一致）；写 0 = 不带。
    "streaming_print_ms": _cards.DEFAULT_PRINT_FREQUENCY_MS,
    "unified_panel": True,    # 推理 + 工具合并为底部一个可折叠面板
    # 面板**收尾**时是否展开（默认收起：展开态很占屏；aiduPOP 同为默认收起）。
    # 2026-09-22 A1 之后它只管**终态**：运行中的展开态走下面那条。
    "panel_expanded": False,
    # A1（用户 2026-09-22 拍板）：**运行中**面板是否展开。true（默认）= 边跑边看过程；
    # false = 回到「全程折叠」的旧观感（收尾仍由 `panel_expanded` 决定）。
    # ⚠️ 生效位置只有两处「运行中建卡实体」：seed 建卡、封旧卡后开的新卡。流式中间帧
    # **永远不带 `expanded`**（`cardview.panel_partial` 固定省略）—— 带了就等于每帧重放
    # 建卡时的展开态，用户手动收起的面板会被下一个 token 顶回展开。
    "streaming_panel_expanded": True,
    #: 核心的工具行要不要进**正文**。默认 False = **吃掉**：那些行（`⚙️ mem0_search: "…"`）
    #: 会被并进流式正文，而同一份信息我们已经在「执行详情」面板里结构化地给了一遍
    #: ⇒ 默认不重复、正文只有回答（用户 2026-09-13 明确要求）。想看核心那套就设 true。
    #: 页脚在上下文用量之外**还要显示哪些指标**（R7）：
    #: ``off``（默认，不改动现有观感）/ ``basic``（+ 缓存命中率 + 本回合 API 次数）/
    #: ``full``（再 + 首字节延迟 TTFB）。**缺数据就少一段，绝不编 0**（见 `cards.footer_line`）。
    "footer_metrics": "off",
    "progress_lines_in_body": False,
    # v0.7.0：own（默认，正文只认插件 on_stream_delta(kind="text") 累积；core 帧只作
    # 刷新信号 / finalize 兜底）。legacy 只保留给旧用例/回退，P2b 归档后删除。
    "body_source": "own",
    # v0.7.1 视觉层过渡键（V0 只登记与告警，行为在 V1–V4 逐步生效）：
    # legacy | structured；structured 引擎尚未实现时按 legacy 运行并留 WARNING。
    "visual_engine": "structured",
    # 卡片顶部状态条显隐；V2 实现前两种取值观感相同并留 WARNING。
    "card_status_header": False,
    # 是否展示推理正文：auto（默认，跟随 Hermes display.show_reasoning）/ on / off。
    # 旧布尔值 true/false 仍然接受（等价 on/off）。auto 在 Hermes 未发送 reasoning delta
    # 时按关闭处理，并在 /larkdeck status 说明原因，见 `_ld_show_reasoning_state`。
    "show_reasoning": "auto",
    "footer": True,           # 页脚：状态 → 耗时 → 模型 → 上下文用量（v0.7.2 起**无短码**）
    # V084（v0.7.16 P2）：「进行中」降级成「⏳ 等待响应」的**陈旧阈值**（秒）。
    # 只作用于判据第 5 条（存活、无 running 工具、无 clarify）；`<=0` 关闭降级；
    # 非法值（布尔 / 非整数 / 转不动）⇒ 退回 200 并留 60s 限流 WARNING。
    "stale_after_s": 200,
    "show_model": True,       # 页脚里显示模型名（面板标题只放思考/工具摘要）
    "context_style": "text",  # 上下文用量样式：text（默认）| bar | both
    # P1b：CardKit 设备字号档位。off（不缩放）| mobile_friendly（PC 小、手机大，正文随设备）
    # | compact（默认：面板/脚注 12px notation，正文 14px normal）| large（整体放大）。
    # 只写 config.style.text_size 的 token 映射 + 给 markdown 元素加 text_size 引用；
    # 不改流式结构，不在流式中途做结构性 patch。2026-09-18：官方 markdown 文档确认
    # `notation` / `normal` 后，把 compact 从默认 off 翻成默认开启（用户要求看得见字号层级）。
    "text_profile": "compact",
    # P2：观感主题。neutral=原符号；ap_lite=抽象 emoji（用户选定默认）；ap_bubble=AP 泡波全量。
    "theme": "ap_lite",
    # 2026-09-17 D3：是否在 markdown 里使用 <font color>。2026-09-18 官方 Card 2.0
    # markdown 文档确认 `<font color='red'>…</font>` 与 14 色枚举（含 grey/green/red/
    # turquoise）后，默认翻成 true —— 用户真机截图里面板状态词/灰色细节必须真的有色。
    # 客户端不认时可在配置里显式关回 `panel_color_tags: false`（纯文本降级仍在）。
    "panel_color_tags": True,
    "model_aliases": "",      # 模型别名："真名=显示名, ..." 或 dict
    "max_reasoning_chars": _cards.MAX_REASONING_CHARS,
    "max_tool_result_chars": _cards.MAX_TOOL_RESULT_CHARS,
    "max_panel_steps": _cards.MAX_PANEL_STEPS,
    "context_max_override": 0,  # 非 0 时钉住上下文上限（自动探测不准时兜底）
}
_CONFIG: Dict[str, Any] = dict(_DEFAULTS)

#: 视觉层三键（V1–V4 已全部落地，不再是「登记未生效」）：改这几个键要**热重载**才换血，
#: 且 `visual_engine` 的 `legacy` 取值自 v0.7.1 起已退役（见 `_ld_visual_engine`）。
_VISUAL_TRANSITION_KEYS = frozenset({"visual_engine", "card_status_header", "show_reasoning"})

#: V2 Working 心跳：每回合至多一个任务，key 与 stream state 相同。
_LD_HEARTBEATS: Dict[str, "asyncio.Task[Any]"] = {}
_LD_HEARTBEAT_INTERVAL = 3.0



#: 启动自检结论，供日志 / doctor 查看。
SELFCHECK: Dict[str, Any] = {"ok": None, "detail": "not run"}

#: `PlatformEntry` 里**不允许**从内置 entry 透传的字段：身份与我们自己的工厂/探测
#: 必须由本插件给值，照抄会把「谁在提供这个平台」或「用哪个工厂」搞错。
#: 其余字段（见 `gateway/platform_registry.py` 的 dataclass）**全部**照抄 ——
#: `register_platform` 整条替换 entry，漏传一个就等于关掉一个能力（第十二路审计实测）。
_IDENTITY_ENTRY_FIELDS = frozenset({"name", "label", "adapter_factory", "check_fn",
                                     "source", "plugin_name"})

#: 钩子订阅结论：``{钩子名: 是否成功}``；空 dict 表示还没跑过 register()。
# ⚠️ R11-A0：**必须进程级共享** —— 两世代各记一份的话，`/larkdeck status` 与启动自检会按
# 「读到哪一代」给出两个不同的答案（钩子 7/7 还是 0/7、命令注册还是没注册），
# 而这两个答案都是**结论性**的、用户会拿去排障。
HOOKS: Dict[str, bool] = _panel.shared_box()["adapter_hooks"]

#: 插件命令名（`/larkdeck status`）与注册结论；`register()` 填 `COMMAND`（同上：进程级共享）。
LARKDECK_COMMAND = "larkdeck"
COMMAND: Dict[str, Any] = _panel.shared_box()["adapter_command"]

#: P1a：`compat.probe_report()` 的**只读快照**（进程级共享，避免世代裂脑）。
#: `build_adapter()` 在算出报告的同一处写入；`/larkdeck status` 只读它。
#: 绝不在命令路径上重新探测：命令可能来自旧世代，而探测读的是「当时接管的那一个基类」。
PROBE_REPORT: Dict[str, Any] = _panel.shared_box()["adapter_probe_report"]

#: P2：官方插件上下文的**只读句柄**（`ctx.get_config` 的绑定方法）。
#: 与 `PROBE_REPORT` 同一条纪律：register() 在最新世代写入，命令路径只从共享盒子取；
#: 命令处理器可能与注册不在同一个模块世代里，两代各存一份会读到不同的配置源。
#: ⚠️ 审计 security B1 后**不再保存 `set_config`**：聊天侧写入路径已移除（handler 拿不到
#: 发送者身份，进程级 env 开关无法安全授权）。写配置走官方 Hermes CLI/文件 + `config reload`。
PLUGIN_CTX: Dict[str, Any] = _panel.shared_box()["adapter_plugin_ctx"]

#: ``plugin.yaml`` 的位置与版本行。版本**每次现读**，不复制成常量 —— 常量会漂
#: （改了清单忘了改常量，卡片就会自信地报一个错的版本号）。
_PLUGIN_MANIFEST = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugin.yaml")
_PLUGIN_VERSION_RE = re.compile(r"^version\s*:\s*([^\s#]+)", re.M)


# ── 同名插件目录遮蔽（V085 / v0.7.17）────────────────────────────────────────
# 2026-10-08 真机事故：磁盘上是 v0.7.16，实际加载的却是 `plugins/larkdeck.bak-<ts>`（v0.7.15）——
# Hermes 扫 `plugins/*/` 的插件清单、按清单里的 **name** 记账，**后扫到的同名顶层目录覆盖先扫到的**
# （`sorted(path.iterdir())` ⇒ 目录名字典序更大的赢）。把旧版本改名留在 `plugins/` 里 = 新代码永不生效，
# 而且**没有任何自动告警**（`hermes plugins list` 会安静地显示生效的那个版本）。
# 这里做三件事：启动时留痕、自检行自报「我是哪一份」、状态卡置顶提示。
# 纪律：只读、绝不抛、绝不猜 —— 读不到就说「读不到」（第三态），不许静默当没事。
_SHADOW_MANIFESTS = ("plugin.yaml", "plugin.yml", "plugin.json")

#: 单测注入点：``""`` = 明确「没有 home」（不扫、不碰真 ``~/.hermes``）；``None`` = 真机取数。
#: 为什么需要它：测试进程里 Hermes 往往**装在同一台机器上**，``manager_snapshot()`` 会真的返回
#: ``~/.hermes`` —— 那样状态卡的行数就取决于「跑测试的人家目录里有没有遮蔽目录」，用例会变得看环境。
_LD_SHADOW_HOME_OVERRIDE: Any = None


def _ld_plugin_dir() -> str:
    """本插件所在目录（清单的目录名）。读不到返回空串（不编）。"""
    try:
        return os.path.dirname(_PLUGIN_MANIFEST)
    except Exception:  # pragma: no cover - 防御性
        return ""


def _ld_plugin_self_descriptor() -> str:
    """自检行末的「我是哪一份」：``v<版本> @ <目录>``；任一段读不到就如实写读不到。

    版本读到时带 ``v`` 前缀（与卡片抬头 ``🃏 larkdeck v0.7.17`` 同形，用户一眼能对上）；
    读不到时**不加** ``v``，直接写「版本读不到」（``v版本读不到`` 只会更糊涂）。
    """
    version = _ld_plugin_version()
    shown = f"v{version}" if version else _i18n.t("cmd.version_unknown")
    where = _ld_plugin_dir() or _i18n.t("cmd.dir_unknown")
    return f"{shown} @ {where}"


def _ld_load_manifest(path: str) -> Any:
    """按 **Hermes 的语义**读插件清单，返回 dict；解析失败/顶层不是映射返回 ``None``。

    为什么不能再用正则猜 YAML（P3-1 F1）：正则既有假阴性（BOM、引号键 `"name":`、
    `name: # 注释` + 下一行值、`!!str`/锚点 ⇒ Hermes 认遮蔽而我们报「无法判定」⇒ 默认卡静默），
    也有假阳性（嵌套 `author:\n  name:`、`description: |` 块、非法 YAML ⇒ 我们报遮蔽、
    `--fix-shadow` 会把 Hermes 根本不加载的目录搬走）。**读不到**（OSError）会抛出，由调用方
    归入「无法判定」；解析不了则等于 Hermes 也不认它（跳过）。
    """
    raw = open(path, "rb").read()            # OSError 交给调用方（⇒ 无法判定）
    text = raw.decode("utf-8-sig")           # 去 BOM
    if path.endswith(".json"):
        import json
        try:
            data = json.loads(text)
        except Exception:
            return None
        # Hermes 只认合法 portable 清单（必须有 $schema），否则直接跳过这个目录（P2-2 必-3b）。
        if not (isinstance(data, dict) and data.get("$schema")):
            return None
        return data
    try:
        import yaml                            # Hermes 自己就是 PyYAML 读法
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            data = yaml.safe_load(text)
        except Exception:
            return None
        return data if isinstance(data, dict) else None
    # 没有 PyYAML 时的**保守**兜底：只认列 0 的简单键（宁缺勿猜 —— 缩进键可能是嵌套映射）。
    out = {}
    for key in ("name", "version"):
        m = re.search(r"^" + key + r"[ \t]*:[ \t]*([^\n]*)", text, re.M)
        if m:
            val = m.group(1).split("#", 1)[0].strip().strip("\"'").strip()
            if val:
                out[key] = val
    return out or None


def _ld_manifest_name(path: str) -> str:
    """清单里的 ``name``；**缺省返回空串**（调用方按 Hermes 语义回退目录名）。"""
    try:
        data = _ld_load_manifest(path)
    except OSError:
        return ""
    if not isinstance(data, dict):
        return ""
    val = data.get("name")
    return str(val).strip() if isinstance(val, (str, int, float)) else ""


def _ld_manifest_version(path: str) -> str:
    """清单里的 ``version``（只用于展示）。"""
    try:
        data = _ld_load_manifest(path)
    except OSError:
        return ""
    if not isinstance(data, dict):
        return ""
    val = data.get("version")
    return str(val).strip() if isinstance(val, (str, int, float)) else ""


def _ld_same_file(a: str, b: str) -> bool:
    """自排除判据：**比 inode**（``os.path.samefile``），不比字符串 —— macOS 大小写不敏感、
    软链写法多样，字符串比较会误判（``install.sh`` 里同一条纪律用 ``-ef``）。"""
    try:
        return os.path.samefile(a, b)
    except Exception:
        try:
            return os.path.abspath(a) == os.path.abspath(b)
        except Exception:
            return False


def _ld_shadow_dirs(plugins_dir: str, self_dir: str) -> Dict[str, Any]:
    """扫 ``plugins_dir`` 里与 ``self_dir`` **同名**的顶层兄弟目录（只读、绝不抛）。

    返回 ``{"win": [(目录名, 版本)], "lose": [...], "unknown": [目录名], "checked": n}``：

    * ``win``     —— 目录名排序**晚于**自己 ⇒ Hermes 注册表会被它覆盖（真遮蔽，要响亮）；
    * ``lose``    —— 排序早于自己 ⇒ 本次不影响加载，但留着迟早出事（登记）；
    * ``unknown`` —— 读不到清单里的 name ⇒ **无法判定**（第三态，不许当没事）。

    判据与 Hermes 一致：它用 ``sorted(path.iterdir())`` 扫，同名顶层目录里**目录名字典序更大的赢**。
    分类子目录（``plugins/<分类>/<目录>``）的键是 ``<分类>/<目录名>``，不参与这条遮蔽。
    """
    out: Dict[str, Any] = {"win": [], "lose": [], "unknown": [], "checked": 0}
    try:
        self_dir = str(self_dir or "").rstrip("/")
        self_name = os.path.basename(self_dir)
        want = _ld_manifest_name(_PLUGIN_MANIFEST) or self_name
        if not want or not os.path.isdir(plugins_dir):
            return out
        for child in sorted(os.listdir(plugins_dir)):
            path = os.path.join(plugins_dir, child)
            if not os.path.isdir(path):
                continue
            if self_dir and _ld_same_file(path, self_dir):
                continue
            out["checked"] += 1
            manifest = ""
            for cand in _SHADOW_MANIFESTS:
                full = os.path.join(path, cand)
                if os.path.isfile(full):
                    manifest = full
                    break
            if not manifest:
                # 目录在、清单找不到：可能只是**不是插件目录**，也可能是**权限**（`os.path.isfile`
                # 会把 PermissionError 吞成 False）。用 `listdir` 探一下：读不到 ⇒ 无法判定（R3），
                # 不能静默跳过 —— `install.sh` 侧对读不到的目录是拒绝安装，两边口径必须一致。
                try:
                    os.listdir(path)
                except OSError:
                    out["unknown"].append(child)
                continue
            try:
                data = _ld_load_manifest(manifest)
            except OSError:
                out["unknown"].append(child)      # 读不到 ⇒ 无法判定（不是「没有」）
                continue
            if data is None:
                continue                          # 解析不了 ⇒ Hermes 也不认它，不猜
            name = str(data.get("name") or "").strip() or child   # 缺 name ⇒ Hermes 回退目录名
            if name == want:
                row = (child, _ld_manifest_version(manifest))
                if child > self_name:
                    out["win"].append(row)
                else:
                    out["lose"].append(row)
    except Exception:
        logger.debug("[larkdeck] 同名插件目录扫描失败", exc_info=True)
        out["unknown"].append(plugins_dir)   # 整个目录读不了：报目录本身，别伪造目录名
    return out


def _ld_shadow_roots() -> List[str]:
    """要扫的 ``plugins`` 根目录（去重保序）。取不到 home 就返回空 —— **绝不猜**。

    优先 Hermes 管理器自报的 home（真机唯一权威；私有名只允许在 :mod:`compat` 里读），
    其次 ``$HERMES_HOME``；两者都没有 ⇒ 空（单测 / 非 Hermes 环境，不许去翻真 ``~/.hermes``）。
    ``HERMES_ENABLE_PROJECT_PLUGINS`` 打开时补 ``<cwd>/.hermes/plugins``：那条路径**优先于**
    用户插件，所以它里面的同名目录比 user 的更能遮蔽（R6）。
    """
    roots: List[str] = []
    home = ""
    if _LD_SHADOW_HOME_OVERRIDE is not None:
        home = str(_LD_SHADOW_HOME_OVERRIDE)
    else:
        try:
            snap = _compat.manager_snapshot()
            home = str((snap or {}).get("home") or "")
        except Exception:
            home = ""
        if not home:
            home = os.environ.get("HERMES_HOME", "") or ""
    if home:
        roots.append(os.path.join(home, "plugins"))
    try:
        if str(os.environ.get("HERMES_ENABLE_PROJECT_PLUGINS") or "") in ("1", "true", "True"):
            roots.append(os.path.join(os.getcwd(), ".hermes", "plugins"))
    except Exception:
        pass
    seen: set = set()
    uniq: List[str] = []
    for root in roots:
        if root not in seen:
            seen.add(root)
            uniq.append(root)
    return uniq


def _ld_shadow_report() -> Dict[str, Any]:
    """把各 plugins 根的扫描结果合成一份（只读、绝不抛）。``scanned=False`` = 没地方可扫。"""
    roots = _ld_shadow_roots()
    win: List[Any] = []
    lose: List[Any] = []
    unknown: List[Any] = []
    self_dir = _ld_plugin_dir()
    for root in roots:
        rep = _ld_shadow_dirs(root, self_dir)
        win += rep["win"]
        lose += rep["lose"]
        unknown += rep["unknown"]
    return {"scanned": bool(roots), "roots": roots, "win": win, "lose": lose, "unknown": unknown}


def _ld_shadow_items(rows: List[Any]) -> str:
    """把 ``[(目录名, 版本)]`` 渲染成「a（v1）、b（v2）」；版本读不到就说读不到。"""
    # 分隔符必须**语言中立**：这条渲染同时服务 zh/en 卡片，硬编码「、」会让英文卡出现中文标点。
    return " · ".join(
        f"{name}（{version or _i18n.t('cmd.version_unknown')}）" for name, version in rows)


def _ld_shadow_card_line(*, detail: bool = False) -> str:
    """`/larkdeck status` 置顶的一行：只在**有遮蔽或无法判定**时返回非空（只读、绝不抛）。"""
    try:
        rep = _ld_shadow_report()
        if not rep["scanned"]:
            return ""
        if rep["win"]:
            # 默认视图与 --detail 都只说「会遮蔽本插件」的目录；`win` 的语义是
            # 「**重启网关后**由它接管」——不是「现在正被遮蔽」（卡片由本进程发出，
            # 真被遮蔽时本进程根本不会存在；P3-2 审计中-2）。
            key = "cmd.shadow_warn_detail" if detail else "cmd.shadow_warn"
            line = _i18n.t(key, n=len(rep["win"]), items=_ld_shadow_items(rep["win"]))
            if detail and rep["unknown"]:
                # 第三态不能因为「已经有 win 了」就被丢掉（R3；neat-freak 必-1）。
                line += "\n" + _i18n.t("cmd.shadow_unknown_detail", n=len(rep["unknown"]),
                                        items=" · ".join(str(x) for x in rep["unknown"]))
            return line
        if detail and rep["unknown"]:
            # 第三态**只在 --detail**（默认卡不加行，R3）：而且要说清「不要直接搬走」——
            # `install.sh` 对认不出来的目录是拒绝且不动（两边口径必须一致，P3-2 审计阻断-1）。
            return _i18n.t("cmd.shadow_unknown_detail", n=len(rep["unknown"]),
                           items=" · ".join(str(x) for x in rep["unknown"]))
        return ""
    except Exception:
        logger.debug("[larkdeck] 遮蔽提示生成失败", exc_info=True)
        return ""


def _log_shadow_scan() -> None:
    """启动自检旁的一行：**有遮蔽就响亮，没有就闭嘴**（不制造噪音）。绝不抛。"""
    try:
        rep = _ld_shadow_report()
        if not rep["scanned"]:
            return
        if rep["win"]:
            logger.warning(
                "[larkdeck] 同名插件目录遮蔽：%s 也声明 name=%s 且排序在后 —— 重启网关后由它们接管，"
                "本插件的新版本就不会生效（本插件目录：%s）。请把它们移出 plugins/ 后重启网关"
                "（或 ./install.sh --copy --fix-shadow）。",
                _ld_shadow_items(rep["win"]),
                _ld_manifest_name(_PLUGIN_MANIFEST) or "larkdeck",
                _ld_plugin_dir() or "?")
        elif rep["lose"]:
            logger.info("[larkdeck] 同级还有同名插件目录（排序在前，本次不遮蔽）：%s —— 建议搬出 plugins/。",
                        _ld_shadow_items(rep["lose"]))
        if rep["unknown"]:
            logger.warning("[larkdeck] 无法判定这些同级插件目录（读不到清单里的 name）：%s —— "
                           "它们可能遮蔽本插件，请人工确认。", "、".join(str(x) for x in rep["unknown"]))
    except Exception:  # pragma: no cover - 防御性
        logger.debug("[larkdeck] 遮蔽自检失败", exc_info=True)


def _apply_metrics_config() -> None:
    """把「别名 + 上下文上限覆盖」推给 :mod:`larkdeck.core.context`（幂等）。"""
    aliases = _cfg_raw("model_aliases")
    if isinstance(aliases, dict):
        _context.set_aliases(aliases)
    else:
        spec = str(aliases or "").strip()
        env = os.environ.get("LARKDECK_MODEL_ALIASES", "")
        _context.set_aliases({}, spec=f"{spec},{env}" if env else spec)
    pinned = _cfg_int("context_max_override", 0)
    # ⚠️ **无条件**推下去（pinned=0 ⇒ None=取消覆盖）。审计 A1 实测：只在 `if pinned`
    # 时调用，会让「官方删键 / 归零 reload」在内存里显示成功、运行时却仍钉着旧上限，
    # 直到重启进程 —— 正是「卡片不许撒谎」要消灭的形态。
    _context.set_context_override(pinned or 0)
    # D3 降级开关：配置关掉后所有 <font color> 渲染走纯文本；无条件推，reload 也生效。
    _cards.set_color_tags_enabled(bool(_cfg("panel_color_tags")))


def configure(**kwargs: Any) -> None:
    """运行时覆盖配置（未知键忽略，不抛）。"""
    for key, value in kwargs.items():
        if key in _DEFAULTS:
            _CONFIG[key] = value
    _apply_metrics_config()


def _remember_plugin_ctx(ctx: Any) -> None:
    """把官方插件上下文的**只读**配置方法存进进程级共享盒子（P2）。

    只拿 `get_config`，拿不到就记 ``None``；`set_config` 不再采集 —— 聊天侧写入路径已
    在审计（security B1）后整体移除：命令处理器只收 `raw_args`，拿不到发送者身份，
    进程级 env 开关无法把「写权限」绑定到操作者。写配置请走官方 Hermes CLI / 配置文件，
    再用 `/larkdeck config reload` 热刷新。
    """
    def _method(name: str) -> Any:
        try:
            value = getattr(ctx, name, None)
        except Exception:
            return None
        return value if callable(value) else None

    PLUGIN_CTX.clear()
    PLUGIN_CTX.update({"get_config": _method("get_config")})


def _apply_ctx_settings(ctx: Any) -> None:
    """从 Hermes 官方插件配置读本插件的设置。

    官方契约是 ``ctx.get_config(key, default)``，读的是
    ``plugins.entries.<plugin_id>.settings.<key>``（旧 ``config`` 子树为迁移兼容）。
    老版本 Hermes / 测试替身没有该方法时静默跳过，环境变量与默认值照旧生效。
    """
    get_config = getattr(ctx, "get_config", None)
    if not callable(get_config):
        return
    found: Dict[str, Any] = {}
    for key in _DEFAULTS:
        try:
            value = get_config(key, None)
        except Exception:
            continue
        if value is not None:
            found[key] = value
    if found:
        configure(**found)


def _cfg_raw(key: str, default: Any = None) -> Any:
    """取原始配置值（字符串/数字原样返回，供样式类开关用）。

    环境变量优先 —— 与 :func:`_cfg` 同一套优先级，只是不做布尔强转。
    """
    env = os.environ.get("LARKDECK_" + key.upper())
    if env is not None and env.strip() != "":
        return env.strip()
    return _CONFIG.get(key, _DEFAULTS.get(key, default))


def _cfg(key: str) -> bool:
    value = _cfg_raw(key)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


#: v0.7.1 V0：未实现配置键的告警限流（5 分钟一条，避免刷日志）。
_VISUAL_WARN_AT: Dict[str, float] = {}

#: ``show_reasoning=auto`` 跟随 Hermes 的短缓存（1 秒）。只缓存自动解析结论，
#: 显式 on/off 与读原始配置永远即时 —— 这样 ``/reasoning on|off`` 的生效延迟 ≤1s。
_SHOW_REASONING_CACHE: Dict[str, Any] = {"at": 0.0, "raw": None, "state": {}}
_SHOW_REASONING_CACHE_TTL = 1.0


def _warn_visual_once(key: str, message: str) -> None:
    now = time.monotonic()
    if now - float(_VISUAL_WARN_AT.get(key) or 0.0) < 300.0:
        return
    _VISUAL_WARN_AT[key] = now
    logger.warning("[larkdeck] %s", message)


def _is_clarify_boundary_text(text: Any) -> bool:
    """是不是核心在 clarify 边界写入的占位正文（只认逐字相等的整段）。"""
    return str(text or "").strip() == CLARIFY_BOUNDARY_TEXT


def _panel_has_running_clarify(chat_id: str) -> bool:
    """当前面板快照里是否有**仍在运行**的 clarify 工具步骤。

    为什么不能只认占位正文：核心边界帧发的是 ``self._accumulated or placeholder`` ——
    只要 clarify 之前已经有任何正文（真机常见：模型先写一段话再调用 clarify），
    那一帧的文本就不是占位，仅靠文本识别会把边界漏掉，主卡又走普通 finalize ⇒
    点击后没有活跃卡可刷新（2026-09-24 真机复现）。clarify 是阻塞工具，**收尾帧里
    它还在 running** 就等价于「这是一个 clarify 边界」，比文本可靠。
    """
    try:
        snap = _panel.snapshot(str(chat_id or "")) or {}
    except Exception:                        # pragma: no cover - 防御性
        return False
    tools = snap.get("tools")
    if not isinstance(tools, list):
        return False
    for item in reversed(tools):
        if not isinstance(item, dict):
            continue
        if str(item.get("name") or "").strip().lower() != "clarify":
            continue
        return str(item.get("status") or "").strip().lower() == "running"
    return False


def _panel_running_tool(chat_id: str) -> str:
    """面板快照里最后一个**仍在运行**的工具名；没有运行中的工具返回空串。

    V082（2026-10-04 用户真机截图）：上游的**交互边界**会在回合中途给流式卡发
    ``finalize=True`` —— ``stream_consumer._handle_approval_boundary`` →
    ``_finalize_boundary_stream``（注释原文「The stream is never kept open across a
    prompt」）。那一刻面板里还挂着 `running` 工具（它正卡在等审批），而我们把
    ``finalize=True`` 一律当回合终态 ⇒ 页脚写「✅ 已完成」，同一张卡上却写着
    `terminal · Running` —— 自相矛盾（用户 2026-10-04 截图）。

    所以这个函数只服务一条展示纪律：**工具还在跑，就不许说「已完成」**
    （→ `panel.status_waiting`）。它**不改任何数据** —— 工具状态照旧由
    `post_tool_call` 收口，这里只是别把「还没结束」渲染成「已结束」。

    与 :func:`_panel_has_running_clarify` 的分工：那个是**边界识别**（只认 clarify，
    用来决定「关不关流」），这个是**状态文案判据**（任何工具都算，只影响页脚）。
    """
    try:
        snap = _panel.snapshot(str(chat_id or "")) or {}
    except Exception:                        # pragma: no cover - 防御性
        return ""
    tools = snap.get("tools")
    if not isinstance(tools, list):
        return ""
    for item in reversed(tools):
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").strip().lower() != "running":
            continue
        return str(item.get("name") or "").strip()
    return ""


def _event_chat_id(event: Any) -> str:
    """从卡片点击事件里尽力取 chat_id（回调 response 不换主卡时，主卡刷新需要它）。"""
    context = getattr(event, "context", None)
    for name in ("open_chat_id", "chat_id"):
        value = getattr(context, name, None)
        if value:
            return str(value)
    if isinstance(context, dict):
        for name in ("open_chat_id", "chat_id"):
            value = context.get(name)
            if value:
                return str(value)
    return ""


#: **仅供单测/探针**强迫某条车道（``"legacy"`` / ``"structured"`` / ``None`` = 生产行为）。
#: 生产不可达：`visual_engine` **配置**路径已在 v0.7.1 退役（plan §9.3），这里只是让
#: 「降级渲染器 + legacy 帧语义」仍能被门禁**直接**打到。
_LD_ENGINE_OVERRIDE: Optional[str] = None

#: `LarkDeckMixin._ld_ck_requests()` 的结果缓存。为什么需要（2026-09-22，审计 B 第 10 条）：
#: 那个静态方法在**每一帧**都会被调用，而函数体里是 `from lark_oapi.api... import ...` ——
#: `lark_oapi` 的子模块是**惰性加载**的，实测一次调用要走上千次 import 机制
#: （单个用例 5.5s 里 5.1s 花在 `importlib` 上；全量变异重验里那条用例要跑 ~500 次）。
#: **只缓存成功结果**：拿不到 SDK 时不缓存（单测里 SDK 会被临时打桩/遮蔽，
#: 「这一次拿不到」不等于「这个进程永远拿不到」——缓存 None 会让后续帧静默落回 patch 车道）。
_LD_CK_REQUESTS_UNSET: Any = object()
_LD_CK_REQUESTS_CACHE: Any = _LD_CK_REQUESTS_UNSET


def _ld_visual_engine() -> str:
    """**唯一引擎是 structured**（V4.7 起；`legacy` 配置路径已退役）。

    纪律（plan §9.3）：V4 删除 legacy **配置路径**、**保留降级渲染器** —— DEGRADE 车道由
    回合状态里的 `engine_stamp=degraded` 驱动（`_ld_stream_frame` 的 `engine_stamp` 判断），
    与配置无关，所以退役配置键不会动到那条安全网。

    `visual_engine=legacy` 现在只产生一条退休告警（限流一次），运行行为仍是 structured；
    真正要回退到旧引擎请 revert 到 v0.7.0 —— 这正是「配置路径删除、代码可回滚」的意思。
    """
    if _LD_ENGINE_OVERRIDE in ("legacy", "structured"):
        return _LD_ENGINE_OVERRIDE
    raw = str(_cfg_raw("visual_engine") or "structured").strip().lower()
    if raw == "legacy":
        _warn_visual_once("visual_engine-retired",
                          "visual_engine=legacy 已退役（v0.7.1 起唯一引擎是 structured，"
                          "降级渲染器仍由 DEGRADE 车道保留）；本进程按 structured 运行，"
                          "如需彻底回退请 revert 到 v0.7.0")
    elif raw != "structured":
        _warn_visual_once("visual_engine-invalid",
                          f"visual_engine={raw!r} 非法，按 structured 运行")
    return "structured"


def _ld_card_status_header_enabled() -> bool:
    """生产读取 ``card_status_header``；V2 实现前两种取值观感相同，非默认值告警。"""
    enabled = _cfg("card_status_header")
    if not enabled:
        _warn_visual_once("card_status_header",
                          "card_status_header=false 已记录；structured canary 下已隐藏状态条，"
                          "legacy 默认仍无 header")
    return enabled


def _ld_show_reasoning_state() -> Dict[str, Any]:
    """``show_reasoning`` 的三态解析结果（``enabled / mode / source / detail``）。

    取值语义（2026-09-24 用户拍板）：
      * ``auto``（默认）—— **跟随 Hermes**：先取 ``display.platforms.feishu.show_reasoning``，
        再取 ``display.show_reasoning``，再按 Hermes 自己的平台档位默认值。这样用户在飞书里
        ``/reasoning on|off`` 或改 Hermes 配置，本插件**无需改配置**就跟着变。
      * ``on`` / ``off`` —— 插件显式覆盖，永远赢过 auto（含 ``true`` / ``false`` 旧布尔值）。
      * 读不到 Hermes 配置 / 读不到 ``plugins.stream_reasoning_deltas`` ⇒ **按关闭**处理
        （fail-closed：宁可少画正文，也不能画一个永远等不到数据的「思考中」）。
      * display 开着但 ``plugins.stream_reasoning_deltas`` 关着 ⇒ 同样关闭正文，
        并在 ``/larkdeck status`` 里写明「Hermes 未发送 reasoning delta」——
        否则用户只会看到「开了 show_reasoning 却没内容」这种静默失败。

    auto 分支缓存 1 秒：``_ld_cardview`` 每帧会问多次，而每次都要读 Hermes 配置；
    1 秒足够让 ``/reasoning on|off`` 在下一次交互里生效，又不会把读配置摊到每个 token。
    """
    raw = _cfg_raw("show_reasoning")
    explicit: Optional[bool] = None
    if isinstance(raw, bool):
        explicit = raw
    else:
        token = str(raw).strip().lower() if raw is not None else "auto"
        if token in ("", "auto", "follow", "hermes"):
            explicit = None
        elif token in ("1", "true", "yes", "on", "show"):
            explicit = True
        elif token in ("0", "false", "no", "off", "hide"):
            explicit = False
        else:
            _warn_visual_once("show_reasoning-invalid",
                              f"show_reasoning={raw!r} 非法，按 auto 处理")
            explicit = None
    if explicit is not None:
        return {"enabled": explicit, "mode": "on" if explicit else "off",
                "source": "explicit", "detail": "插件显式设置"}
    now = time.monotonic()
    cache = _SHOW_REASONING_CACHE
    if (now - float(cache.get("at") or 0.0) < _SHOW_REASONING_CACHE_TTL
            and cache.get("raw") == raw
            and isinstance(cache.get("state"), dict)):
        return dict(cache["state"])
    hermes_on = _compat.hermes_show_reasoning_enabled("feishu")
    if hermes_on is None:
        state = {"enabled": False, "mode": "auto", "source": "hermes-unreadable",
                 "detail": "读不到 Hermes 的 display.show_reasoning，按关闭处理"}
    elif not hermes_on:
        state = {"enabled": False, "mode": "auto", "source": "hermes-off",
                 "detail": "Hermes 的 display.show_reasoning 未开启"}
    else:
        deltas = _compat.hermes_stream_reasoning_deltas_enabled()
        if deltas is False:
            state = {"enabled": False, "mode": "auto", "source": "no-deltas",
                     "detail": "Hermes 未发送 reasoning delta"
                               "（plugins.stream_reasoning_deltas 未开）"}
        elif deltas is None:
            state = {"enabled": False, "mode": "auto", "source": "deltas-unreadable",
                     "detail": "读不到 Hermes 的 reasoning delta 开关，按关闭处理"}
        else:
            state = {"enabled": True, "mode": "auto", "source": "hermes-on",
                     "detail": "跟随 Hermes display.show_reasoning"}
    cache["at"], cache["raw"], cache["state"] = now, raw, state
    return dict(state)


def _ld_show_reasoning() -> bool:
    """生产读取 ``show_reasoning`` 的布尔结论（解析细节见 :func:`_ld_show_reasoning_state`）。"""
    return bool(_ld_show_reasoning_state().get("enabled"))


def _as_int(value: Any) -> Optional[int]:
    """把配置值归一成 ``int``；**不可用**（转不动 / ``nan`` / ``inf``）返回 ``None``。

    与 :func:`_cfg_int` 拆开是为了让调用方能**区分「没配」与「配了个不可用的值」** ——
    第八路审计实测：`_cfg_int` 会把坏值悄悄塌成默认，于是
    ``if value > high`` 那类范围检查永远见不到它们，写 ``streaming_print_ms: "fast"``
    与什么都不写完全无法区分（零日志）。

    ⚠️ 必须接住 ``OverflowError``：``int(float("inf"))`` 抛的是它。配置里写
    ``inf`` / ``1e999`` / ``.inf``（YAML 都合法）时，这个值会经 ``configure()``
    一路穿到 ``register()``，而那里没有任何 try —— 结果是插件注册整体失败、
    **静默退回纯文本**，正是本项目最怕的失败模式（已实测复现）。
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    try:
        return int(number)
    except (TypeError, ValueError, OverflowError):
        return None


def _cfg_int(key: str, default: int = 0) -> int:
    """取整数配置；坏值（含没配）一律退回 ``default``，**绝不抛**。"""
    value = _as_int(_cfg_raw(key))
    return default if value is None else value


def _print_frequency_ms() -> int:
    """``streaming_print_ms`` 的取值（客户端打字机的逐字间隔）。

    只做一件事：**越界不静默**。``cards.streaming_config()`` 会把越界值夹回默认
    （那层是纯函数、不许有 I/O），但用户写 ``streaming_print_ms: 5000``（想要「最慢」）
    时得到的是 15ms（视觉上等于没有动画）—— 第七路审计实测这时**零日志**，
    排查方向会被完全带反。所以这里按本项目对诊断日志的约定（限流 60 秒一条）如实报出来。
    """
    default = _cards.DEFAULT_PRINT_FREQUENCY_MS
    high = _cards.PRINT_FREQUENCY_MAX_MS
    raw = _cfg_raw("streaming_print_ms")
    value = _as_int(raw)
    if value is None and raw is not None:
        # 配了个**转不动**的值（"fast" / "" / [] / {} / inf / nan / 1e999）：
        # 与「什么都没配」必须能区分开，否则用户改了半天配置看不到任何反应
        _log_print_ms_once(f"{raw!r} 不是可用的数字", default)
        return default
    if value is None or value <= 0:
        # 没配 / 0 / 负数：0 = 关掉打字机（`cards.card()` 那边 `_positive` 判掉这个字段），
        # 是**正常取值**，不报警
        return default if value is None else value
    if value > high:
        # `5000` 的语义是用户想要「最慢」，实际会退回 15ms（视觉上等于没有动画）
        _log_print_ms_once(f"{raw!r} 超出 [1,{high}]ms", default)
        return default
    return value


#: C8 观测留痕的限流表：``(key, status) -> 上次记录时刻``。有界（见 `_MAX_STATUS_LOGS`），
#: 防止长跑进程里随回合数无界增长。
_LD_STATUS_LOGS: Dict[Tuple[str, str], float] = {}
#: 每个 key **上次记录的结论**：结论一变立刻记（"状态变化必记"）。
_LD_STATUS_LAST: Dict[str, str] = {}
_MAX_STATUS_LOGS = 256
_LD_STATUS_LOG_INTERVAL_S = 60.0


def _ld_log_value(value: Any) -> str:
    """把字段值洗成**单行无空格**的 ``key=value`` 值（否则日志没法按空格切字段）。"""
    text = str(value)
    for bad in (" ", "\t", "\n", "\r"):
        text = text.replace(bad, "_")
    return text[:48] or "-"


def _ld_status_should_log(key: str, status: str) -> bool:
    """C8 节流：**结论变了立刻记**，否则同一个 `(key, status)` 60 秒最多一条。

    为什么两条都要：只按 60s 限流会丢掉"它什么时候开始撒谎"（真机排障最要紧的一条）；
    只按变化记又会被心跳每 3s 一拍的**同结论**刷屏（心跳路径每次都会重算判据）。
    """
    now = time.monotonic()
    changed = _LD_STATUS_LAST.get(key) != status
    at = _LD_STATUS_LOGS.get((key, status), 0.0)
    if not changed and now - at < _LD_STATUS_LOG_INTERVAL_S:
        return False
    _LD_STATUS_LAST[key] = status
    _LD_STATUS_LOGS[(key, status)] = now
    if len(_LD_STATUS_LOGS) > _MAX_STATUS_LOGS:
        oldest = min(_LD_STATUS_LOGS.items(), key=lambda kv: kv[1])[0]
        _LD_STATUS_LOGS.pop(oldest, None)
    if len(_LD_STATUS_LAST) > _MAX_STATUS_LOGS:
        for stale_key in list(_LD_STATUS_LAST)[:-_MAX_STATUS_LOGS]:
            _LD_STATUS_LAST.pop(stale_key, None)
    return True


def _turn_of_key(key: Any) -> str:
    """流 key（``chat:turn``）里的 turn 段；取不到就回 ``""``（**绝不抛**）。"""
    text = str(key or "")
    _, _, turn = text.partition(":")
    return turn.strip()


def _panel_turn_of(snap: Any) -> str:
    """面板快照里记的 ``turn_id``；取不到就回 ``""``（**绝不抛**）。"""
    try:
        return str((snap or {}).get("turn_id") or "").strip()
    except Exception:      # pragma: no cover - 防御性：状态是装饰
        return ""


def _stale_after_s() -> int:
    """``stale_after_s`` 的取值（秒）：**只有这一条降级判据的开关与阈值**。

    语义（P0 收敛 + C6）：
      * 没配 ⇒ 默认 :data:`_STALE_AFTER_S_DEFAULT`（200）；
      * ``<= 0`` 的**整数** ⇒ **关闭降级**（正常取值，不报警）；负的**非整数**（``-1.9``）
        属非法值 ⇒ 退回默认 + WARNING（口径统一：本键只认整数秒）；
      * 非法（``true``/``false`` 这类布尔、``1.9`` 这类非整数、``"abc"``/``[]``/
        ``inf``/``nan`` 转不动）⇒ 退回默认 + 60 秒限流 WARNING，**绝不静默**。

    ⚠️ 两道顺序很关键（否则校验形同虚设）：
      1. **布尔必须在 `_as_int` 之前判掉** —— Python 里 ``bool`` 是 ``int`` 的子类，
         ``_as_int(True) == 1`` ⇒ 用户写 ``stale_after_s: true`` 会被当成"1 秒"，
         比默认值激进 200 倍，且**没有任何日志**；
      2. **非整数浮点/字符串必须在 `_as_int` 之前判掉** —— ``_as_int("1.9") == 1``
         （截断），同样会静默变成 1 秒。

    ⚠️ **字符串校验必须是 ASCII 的**（审计 A 的边缘反例）：`str.isdigit()` 与 `float()`
    都认 **Unicode 数字** —— 全角 ``"１"``、阿拉伯-印度数字 ``"١"`` 都能过 `isdigit()`，
    然后被 `_as_int` 变成 1 秒；``Decimal("1.9")`` / ``Fraction(19, 10)`` 这类"数值型
    但不是 float"也会绕过上面的整值检查被截断。所以：
      * 字符串一律走 :data:`_STALE_INT_RE`（ASCII 正则），不认 Unicode 数字；
      * **非 `int`/`float`/`str` 的数值型**（Decimal / Fraction / 自定义 `__int__`）一律
        当非法值退回默认 —— 宁可不认，也不静默截断。
    """
    default = _STALE_AFTER_S_DEFAULT
    raw = _cfg_raw("stale_after_s")
    if raw is None:
        return default
    if isinstance(raw, bool):
        _log_stale_once(f"{raw!r} 是布尔值（要关降级请写 0 或负整数）", default)
        return default
    if isinstance(raw, float) and not float(raw).is_integer():
        _log_stale_once(f"{raw!r} 不是整数秒", default)
        return default
    if isinstance(raw, str):
        # ⚠️ 必须 ASCII（审计 A 反例）：`"１".isdigit()` 为真、`float("１")` 也能转，
        # 全角数字会被静默当成 1 秒。正则只认 ASCII 十进制整数。
        if not _STALE_INT_RE.fullmatch(raw.strip()):
            _log_stale_once(f"{raw!r} 不是整数秒", default)
            return default
    elif not isinstance(raw, (int, float)):   # bool 已判掉；Decimal/Fraction/bytes 一律不认
        _log_stale_once(f"{raw!r} 既不是整数也不是整数字符串", default)
        return default
    value = _as_int(raw)
    if value is None:
        _log_stale_once(f"{raw!r} 转不成整数秒", default)
        return default
    return value


def _log_stale_once(why: str, fallback: int) -> None:
    """`stale_after_s` 取值有问题的限流告警（60 秒一条，绝不静默）。"""
    now = time.monotonic()
    if now - getattr(_log_stale_once, "_at", 0.0) < 60.0:
        return
    _log_stale_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] stale_after_s 配置有问题：%s —— 已退回 %d 秒"
                   "（进行中降级成「等待响应」的阈值；0 或负数 = 关闭降级）",
                   why, fallback)


def _log_print_ms_once(why: str, fallback: int) -> None:
    """`streaming_print_ms` 取值有问题的限流告警（60 秒一条，绝不静默）。"""
    now = time.monotonic()
    if now - getattr(_log_print_ms_once, "_at", 0.0) < 60.0:
        return
    _log_print_ms_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] streaming_print_ms 配置有问题：%s —— 已退回 %dms"
                   "（打字机逐字间隔；0 才是「关掉打字机」）", why, fallback)


def _card_body_bytes(body: str) -> int:
    """正文进卡片后的 **JSON 字节数**（= 判据口径，见 :data:`_MAX_TRACKED_TEXT`）。

    ⚠️ 为什么不能用 `len(body.encode())`：卡片 JSON 会把 ``\n`` ``"`` ``\\`` ``\t`` 转义成
    两字节，所以**JSON 口径 ≥ 原始口径**。第九路审计实测：两者混用会重新打开一条静默窗口 ——
    正文 126900 字节 + 300 个换行（原始口径"在阈值内"⇒ 正文被留下）时，那张带小面板的卡
    127750 字节**装得下**、patch 也确实发了、`code=0`，但**载荷里没有颜色**（守卫按 JSON 口径
    算出的 127202 + 壳 545 越过了 128000）⇒ 用户还是看不到中止色，唯一日志还不提颜色。
    判据与守卫必须同口径，这就是那个口径。
    """
    try:
        return len(json.dumps(str(body or ""), ensure_ascii=False).encode("utf-8", "ignore"))
    except Exception:                     # pragma: no cover - 防御性（str 不会失败）
        return len(str(body or "").encode("utf-8", "ignore"))


def _sanitize_for_send(text: str) -> str:
    """**要发出去的这一份**做 markdown 卫生 —— 并带一道**同口径**的字节闸门。

    两道判据合在一个函数里，理由（R6a 审计低-1/低-2）：

      * `sanitize_markdown` 对「标题密集」的正文**只会变长**（每个降级标题 +2 字节；只有删
        游离 `**` 才会 −2），于是存在一条窄带：**卫生前**的文本过了闸门、**卫生后**的那份
        超出上限。审计构造过 `raw 128000 字节 / 卫生后 128080 字节（40 个标题）`。
        收尾帧原本**一道闸门都没有**（`_ld_build_card` 刻意不截断正文），后果是发送失败 ⇒
        fail-open 到 `edit_message`/`send()`（同样是超限卡）⇒ 再失败 ⇒ 官方纯文本分块，
        用户从「一张卡」退化成「若干条纯文本」。
      * 闸门必须量**要发出去的那一份**（`docs/internal/lessons.md` 推论 13 的口径病）：量的对象
        和发的对象不是同一份时，两个判据各自都对、合起来还是漏。

    超限时**退回原文**而不是丢弃卫生后的内容：原文就是上一帧用户已经看到的那份，
    它至少是「能发出去的」（不变量 2：宁可少一点格式，也不能丢消息）。
    """
    if not isinstance(text, str) or not text:
        return text
    clean = _cards.sanitize_markdown(text)
    if clean == text:
        return text
    size = _card_body_bytes(clean)
    if size > _cards.FEISHU_CARD_BYTE_LIMIT:
        _log_sanitize_reverted_once(size)
        return text
    return clean


def _log_sanitize_reverted_once(size: int) -> None:
    """卫生后的文本超上限、退回原文的限流告警（60 秒一条）—— 绝不静默。"""
    now = time.monotonic()
    if now - getattr(_log_sanitize_reverted_once, "_at", 0.0) < 60.0:
        return
    _log_sanitize_reverted_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] markdown 卫生后的正文 %d 字节超过飞书实测硬上限 %d —— "
                   "本次退回原文（少一点格式，不冒「卡发不出去、整条回答掉成纯文本」的风险）",
                   size, _cards.FEISHU_CARD_BYTE_LIMIT)


def _stop_redraw_would_paint(body: str, *, panel: Any = None,
                             footer: Any = None,
                             structured_card: Optional[Dict[str, Any]] = None) -> bool:
    """**真正的判据**：留下这段正文之后，`/stop` 那张卡能不能既发得出去、又带上中止色。

    为什么不能只看「正文 JSON 字节 ≤ 阈值」（第十路审计实测出来的两条缝）：
    真实卡片的固定开销**随正文形状变化**（`config.summary` 会把正文 flatten 再截到 120 字），
    所以任何单一常量都只在一个方向上安全：

      * 阈值取得太保守 ⇒ 正文被判「存不下」丢掉，而那张卡其实**发得出去也画得上色**
        ⇒ `/stop` 一次 patch 都不发（这是 2026-09-13 我自己引入的一条窄回归：
        反斜杠 / `\t` 形状、~127KB 正文、窗口 50~284 字节）；
      * 阈值取得太宽 ⇒ 正文留下了、但那句话「装得下」是假的 ⇒ patch 发了、`code=0`、
        **载荷里没有颜色**（第九路 F1 的原始症状，纯 CJK 形状下有 67 字节的带）。

    与其调常量，不如**直接问真正的问题**：按 `_ld_redraw_one_stopped` 的同一条构造路径造出
    带状态小面板的卡，要求「字节数 ≤ 飞书实测硬上限」**且**「卡里真的有那个面板」。
    只在超出近似阈值这条**罕见**分支上调用，代价可以忽略。

    判不出来时（异常）返回 ``True``：**丢正文的代价比多留一份大**（丢 = 中止时不变色）。
    """
    try:
        if structured_card is not None:
            # V4.12：structured 车道**只用一条单调判据** —— 降载后那张真卡的字节数。
            # 不要求「面板必须在」：结构化卡的停止色落在**卡级 header**（黄），而面板正是
            # 超预算时第一个被丢的（V4.11 阶梯）。加颜色条件会让判据随装饰体积抖动，
            # 关于尺寸**非单调**（实测 126608 判 False、126726 判 True），而调用方的
            # 边界推断假定单调 ⇒ 会出现「判据说画得上色、实际白丢正文」。
            return _cards.card_bytes(structured_card) <= _cards.FEISHU_CARD_BYTE_LIMIT
        # 优先用**真实卡的面板**（`_ld_redraw_one_stopped` 会带 `_ld_panel(chat)`）：
        # `fit_reply_card` 先受 40000 软预算约束，长正文 + 大面板会被降成 no-panel ⇒
        # 只按 status_shell 判会得出「留正文」而真实 `/stop` 卡没有面板/没有颜色
        # （2026-09-18 审计 A/F1）。panel=None 时才退回旧的状态 shell 兜底。
        shell = panel
        if shell is None:
            shell = _cards.status_shell(_cards.unified_panel(status=_panel.STATUS_STOPPED))
        if shell is None:                     # 连状态色都造不出来 ⇒ 没有「保色」这回事
            return True
        node, _tier = _cards.fit_reply_card(body, panel=shell, footer=footer)
        # 与 `_ld_build_card` **同一条构造路径**：字号档位也会加 `config.style.text_size`
        # 与元素 `text_size` 字段（默认 compact 下实测 +~300 字节）。漏掉这一步，
        # 判据会比真实 `/stop` 卡小一截 ⇒ 留下「发出去就超限」的正文。
        node = _cards.apply_text_profile(node, _cfg_raw("text_profile"))
        if _cards.card_bytes(node) > _cards.FEISHU_CARD_BYTE_LIMIT:
            return False
        return '"collapsible_panel"' in json.dumps(node, ensure_ascii=False)
    except Exception:
        logger.debug("[larkdeck] 中止重绘可行性判定异常，保守保留正文", exc_info=True)
        return True


#: CardKit 元素角色 —— 决定「这个元素写失败时这一帧怎么办」（处置矩阵见 docs/internal/plans/plan-v1.md 附录 A）。
#: R1 只把顺序与账本抽出来，**处置仍是老的**（正文/面板失败都 fail-open）；R2/R5 再按角色分档。
_CK_ROLE_ANSWER = "answer"      # 提交点：没有它这张卡就没有意义
_CK_ROLE_PANEL = "panel"        # 内容型装饰（面板正文）
_CK_ROLE_DECOR = "decor"        # 纯装饰（页脚 / 状态色 / summary），R2 起才会出现


def _log_ck_seq_invalid_once(raw: Any) -> None:
    """回合状态里的序号是坏值（字符串/负数/None 之外的怪东西）时限流告警。

    为什么必须留痕：坏值本身不会丢消息（外层 except 会兜住并让这一帧 fail-open），
    但「为什么这个回合掉成纯文本了」在真机上只有这一条线索。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_seq_invalid_once, "_at", 0.0) < 60.0:
        return
    _log_ck_seq_invalid_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] 回合状态里的 ck_seq 不是可用的整数（%r）—— 按 0 处理；"
                   "这一帧可能因此撞号（服务端回 300317）", raw)


def _ck_seq(state: Dict[str, Any]) -> int:
    """回合状态里的 ``ck_seq`` → 可用的非负整数（**坏值归零 + 留痕，绝不抛**）。

    收口成一个函数而不是在五个调用点各写一遍 `int(state.get("ck_seq") or 0)`：散着写就是
    「同一件事多个口径」（推论 13），而且 `int("abc")` 会抛 —— 抛出去会被帧路径的外层
    except 兜住 ⇒ 整回合掉 native，用户只见「卡片怎么不变了」。R1 审计实测：把状态里的
    序号写成字符串，四门禁**全绿**（Y3）。
    """
    raw = state.get("ck_seq")
    if isinstance(raw, bool) or not isinstance(raw, int):
        if raw is not None:
            _log_ck_seq_invalid_once(raw)
        return 0
    if raw < 0:
        _log_ck_seq_invalid_once(raw)
        return 0
    return raw


def _ck_elems_from_card(card: Dict[str, Any]) -> List[str]:
    """从**真正建出来的那张卡**里抽出「可流式写的元素 id」——结构的**唯一来源**。

    为什么从卡 JSON 里抽，而不是「再读一遍配置算一遍」：`_ck_elems_for_entity()` 与
    `cards.cardkit_entity_card(panel=…)` 各自读一次 `_cfg("unified_panel")`（`_ld_panel_markdown`
    内部还有第三次），是**三个可以分叉的真相源**。R2 往结构里加页脚/状态元素时只要漏一处，
    症状就是「每帧去写一个卡里不存在的 id」⇒ `300313` 每帧失败 ⇒ 本回合掉 native +
    DM 里第二张卡（R1 审计的 U3）。从卡里抽，这种分叉**在构造上不可能发生**。
    """
    out: List[str] = []
    for rid in _cards.CARDKIT_STREAM_IDS:
        found = False
        stack: List[Any] = [card]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if node.get("element_id") == rid:
                    found = True
                    break
                stack.extend(node.values())
            elif isinstance(node, (list, tuple)):
                stack.extend(node)
        if found:
            out.append(rid)
    return out


def _ck_has_panel_from_card(card: Dict[str, Any]) -> bool:
    """V075：这张实体卡里有没有外层 `panel` 元素。

    `_ck_elems_from_card` 只抽 `CARDKIT_STREAM_IDS`（answer / panel_body / panel_tools / footer），
    外层 `CARDKIT_PANEL_ID` **不在其中** ⇒ 不能拿 `"panel" in ck_elems` 判断。
    心跳合卡写 panel 前必须知道它真的存在，否则会每拍撞 300313。
    """
    target = str(getattr(_cards, "CARDKIT_PANEL_ID", "panel") or "panel")
    stack: List[Any] = [card]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("element_id") == target:
                return True
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


def _ck_panel_partial_for_state(panel: "_cardview.PanelView",
                                state: Optional[Dict[str, Any]] = None,
                                ) -> Tuple[Dict[str, Any], str, Dict[str, Any]]:
    """面板 partial + 稳定签名 + 轮次 id 账本（2026-09-24 自动折叠/手动保持）。

    返回 ``(partial, signature, updates)``：

    * ``partial`` —— 真正发给 ``partial_update_element`` 的载荷。嵌套轮里只有
      「这一轮第一次以该 element_id 出现」才带 ``expanded``；已在 ``state["ck_round_ids"]``
      里记过的 id 一律省略 ⇒ 用户手动收起/展开不会被后续帧遮蔽。
    * ``signature`` —— **发送成功后**这张卡的稳定形态签名：所有嵌套轮的 ``expanded`` 都已
      省略。下一帧若内容不变就能直接跳过；不会为了补一个「省略 expanded」而多发一次写。
    * ``updates`` —— 成功后要并回回合状态的字段（当前是 ``ck_round_ids``）。调用方**必须
      在写成功之后**才合并；写失败不合并 ⇒ 下一帧仍把 expanded 带上重试，避免「第一次
      没写成功、第二次却按已存在省略 expanded」导致活轮以折叠态出生。

    为什么 finalized 的轮要换 element_id：同一 id 上带 ``expanded=false`` 会被客户端当成
    「与用户手动状态冲突」而忽略（真机探针：手动展开的第 1 轮，同 id + 显式 false 仍展开）；
    换一个新 id 再带 false，客户端按新元素建，折叠立刻生效（同探针：第 2 轮换 id 后收起）。
    id 只换这一次，之后继续省略 expanded ⇒ 用户再手动展开该已结束轮，也不会被后续 token 收回。
    """
    partial = _cardview.panel_partial(panel)
    rounds = list(getattr(panel, "reasoning_rounds", ()) or ())
    finalized_by_id = {_cardview.reasoning_panel_element_id(r): bool(r.finalized)
                       for r in rounds}
    prev = (state or {}).get("ck_round_ids")
    if isinstance(prev, dict):
        sent = {str(key) for key in prev}
    elif isinstance(prev, (set, frozenset, list, tuple)):
        sent = {str(key) for key in prev}
    else:
        sent = set()
    elements = partial.get("elements")
    seen: set = set()
    if isinstance(elements, list):
        for element in elements:
            if not isinstance(element, dict):
                continue
            element_id = str(element.get("element_id") or "")
            if element_id not in finalized_by_id:
                continue
            seen.add(element_id)
            if element_id in sent:
                element.pop("expanded", None)
            else:
                element["expanded"] = not finalized_by_id[element_id]
    # 稳定签名：把嵌套轮里的 expanded 全部拿掉（发送成功后卡上就是「只留客户端状态、
    # 后续不再重放 expanded」的形态）。只浅拷顶层元素 dict，不动嵌套内容。
    stable_elements: List[Any] = []
    for element in elements if isinstance(elements, list) else []:
        if (isinstance(element, dict)
                and str(element.get("element_id") or "") in finalized_by_id):
            stable_elements.append({key: value for key, value in element.items()
                                    if key != "expanded"})
        else:
            stable_elements.append(element)
    stable = {**partial, "elements": stable_elements}
    try:
        signature = json.dumps(stable, sort_keys=True, ensure_ascii=False)
    except Exception:                    # pragma: no cover - 载荷必然可序列化，防御性
        signature = json.dumps(partial, sort_keys=True, ensure_ascii=False)
    updates: Dict[str, Any] = {"ck_round_ids": {element_id: True for element_id in seen}}
    return partial, signature, updates


def _panel_view_cache(panel: "_cardview.PanelView") -> Optional[Dict[str, Any]]:
    """把这一帧的面板视图序列化进流状态（只存**本回合**自己的过程数据）。

    为什么需要：收尾整卡是在回合结束之后才处理的，而收尾帧要重新读
    `_panel.snapshot(chat)`。真机 2026-09-24 实测：回合结束后核心立刻启动
    background review（同一 session，新 hook turn），`on_stream_start` 先清了面板桶，
    主回合的收尾帧随后才到 ⇒ 快照为空 ⇒ 收尾卡的外层面板**里面什么都没有**（用户截图）。
    流状态里缓存最后一帧的面板数据，收尾时快照为空就回退到它，面板内容不丢。
    """
    try:
        return {
            "title": panel.title,
            "expanded": bool(panel.expanded),
            "collapsed_hint": str(panel.collapsed_hint or ""),
            "tool_icon_mode": str(panel.tool_icon_mode or "line"),
            "rounds": [{
                "index": int(round_view.index),
                "text": str(round_view.text or ""),
                "elapsed_ms": round_view.elapsed_ms,
                "finalized": bool(round_view.finalized),
            } for round_view in (panel.reasoning_rounds or [])],
            "tools": [{
                "name": str(tool.name or ""),
                "title": str(tool.title or ""),
                "status": str(tool.status or "running"),
                "duration_ms": tool.duration_ms,
                "detail": str(tool.detail or ""),
                "result_block": str(tool.result_block or ""),
                "error_block": str(tool.error_block or ""),
                "icon_token": str(tool.icon_token or ""),
            } for tool in (panel.tools or [])],
        }
    except Exception:                        # pragma: no cover - 防御性
        return None


def _restore_panel_view_cache(panel: "_cardview.PanelView",
                              cache: Optional[Dict[str, Any]]) -> bool:
    """收尾帧在快照为空时用流状态缓存恢复面板内容；成功返回 True。"""
    if not isinstance(cache, dict):
        return False
    try:
        rounds = [
            _cardview.ReasoningRoundView(
                index=int(item.get("index") or 0),
                text=str(item.get("text") or ""),
                elapsed_ms=item.get("elapsed_ms"),
                # 收尾帧里所有轮都已结束：最后一轮在缓存时可能还是 live，
                # 不置 True 的话收尾卡上它会保持展开（与 A1 语义相反）。
                finalized=True,
            )
            for item in (cache.get("rounds") or []) if isinstance(item, dict)
        ]
        tools = [
            _cardview.ToolStepView(
                name=str(item.get("name") or ""),
                title=str(item.get("title") or ""),
                status=str(item.get("status") or "running"),
                duration_ms=item.get("duration_ms"),
                detail=str(item.get("detail") or ""),
                result_block=str(item.get("result_block") or ""),
                error_block=str(item.get("error_block") or ""),
                icon_token=str(item.get("icon_token") or _cardview.ICON_TOKENS["fallback"]),
            )
            for item in (cache.get("tools") or []) if isinstance(item, dict)
        ]
        if rounds:
            panel.reasoning_rounds = rounds
        if tools:
            panel.tools = tools
        if cache.get("collapsed_hint"):
            panel.collapsed_hint = str(cache["collapsed_hint"])
        if cache.get("title") is not None:
            panel.title = cache["title"]
        if cache.get("tool_icon_mode"):
            panel.tool_icon_mode = str(cache["tool_icon_mode"])
        return bool(rounds or tools or cache.get("collapsed_hint"))
    except Exception:                        # pragma: no cover - 防御性
        return False


class _CkResult(NamedTuple):
    """一次 CardKit 写的**结果三件套**：成功与否 + 返回码 + 原始 msg。

    为什么不再只返回 bool（R5）：处置**分档**需要码（`300309` 会话已关 ⇒ 转 patch 车道；
    `230020` 限流 ⇒ 重试），而「一批里哪个 id 是坏的」只能从 **msg** 里读出来 ——
    真机实测（`probe_ck_stream_ops.py --lanes`）：
    ``code=300313 · msg='ErrMsg: not find elementID : ghost_missing_element; '``
    ⇒ 服务端**会点名**坏 id。只看 bool 的话，「整批标死」是唯一能做的事（R2 审计第 3 条
    就是这么记的）；有了 msg 就能**只标坏的那个**，其余装饰下一帧照常写。
    """
    ok: bool
    code: int
    msg: str

    def bad_element_id(self) -> Optional[str]:
        """从 msg 里解析被服务端点名的坏 `element_id`（解析不出返回 ``None``）。

        ⚠️ 两道收紧（R5 审计的中-4，两个反例都是实测 msg 形状）：
          * **只在 `300313`（元素不存在）这个码上解析** —— 别的码的 msg 里出现 `elementID :`
            往往是在描述**上下文**（实测：`... elementID : panel_body content is too long,
            (the offending field is footer)` ⇒ 真凶是 footer，照解析会把好元素标死）；
          * **不截断 id**：id 字符集 `[A-Za-z0-9_]{1,20}` 是**我们自己建元素时**的规约，
            而服务端回显的可能是别人给的长 id（实测 21 字符被旧正则截成 20）⇒ 截断后匹配不上，
            调用方会「一个都不标死」而日志还说「只标死它」。所以这里贪婪匹配，
            **由调用方拿结果去和这一批的 op 对**（对不上就整批标死）。
        """
        if self.code != 300313:
            return None
        found = _CK_BAD_ELEMENT_RE.search(self.msg or "")
        return found.group(1) if found else None

    def inner_code(self) -> Optional[int]:
        """从 msg 里解析**内层码**（解析不出返回 ``None``，**绝不返回 0**）—— R11-B2。

        为什么需要它：`300315` 是运行时 `card_element.create` 被拒的**包装码**，同一个外层码
        下至少两种真原因（2026-09-15 真机实测，`probe_ck_stream_ops.py --capacity-codes`）：
        内层 `300305` = 元素数到顶、内层 `300301` = id 错（重复/格式）。不解析内层码就只能
        「按外层码一刀切」，而这两种病的修法完全相反。

        ⚠️ **绝不返回 0** 是硬纪律：`_ld_response_code(None)` 恰好就是 0，而 0 在飞书那侧是
        **成功**的语义 —— 一个「解析不出来」被读成「成功码」会把失败判成成功。本文件已经踩过
        同一个陷阱一次（`_ld_ck_settings` 里「老 SDK 缺模型时抛错而不是返回 None」那段）。
        所以「内层码真的是 0」与「解析不出」都返回 ``None``（0 不携带任何信息）。

        ⚠️ **已知风险面**（B2 审计低-1，**未经真机采样**，只记在这里不许当成实测）：
        正则只认「`code` 紧跟冒号」这一种标签形状，所以假想形状
        ``[limit, Code: 300305: exceeded]``（**描述码**后面紧贴冒号）也会被抓到。
        影响面是**有界的**：真机两条字面里权威内层码都在 msg 末尾，取最后一个匹配就是它
        （实测 `[... Code: 300305: x], code: 300301; ` ⇒ `300301`）；只有「msg 里根本没有
        尾部 `code:`」时才会读到描述码，而那时无论读成哪个内层码，**处置都是确定性失败**
        （不重试、留痕），差别只在 `_ck_reject_reason()` 那句原因怎么写。
        ⇒ 想收紧就得先拿到真机样本（附录 F 的规矩：不许猜），别照着假想形状改正则。
        """
        found = _CK_INNER_CODE_RE.findall(str(self.msg or ""))
        if not found:
            return None
        return int(found[-1]) or None

    def capacity_exceeded(self) -> bool:
        """这次写/建是不是**元素数到顶**（R11-B2）。

        判据必须是**两个码 + 内层码**，不能只看外层：
          * 外层 `300305` ⇒ 是（建实体时服务端直接回它，P7 实测）；
          * 外层 `300315` ⇒ **只在内层码也是 `300305` 时**才算（否则那是重复 id 等别的病）。
        处置（附录 A）：**确定性失败 —— 不重试、留痕**；正文列拿到它仍是 **FATAL**（fail-open）。
        """
        if self.code == _CAPACITY_CODE:
            return True
        return self.code == _CAPACITY_WRAPPER_CODE and self.inner_code() == _CAPACITY_CODE


#: 从 CardKit 的 msg 里抓坏元素 id 的正则。
#: ⚠️ **故意不写长度上界**：上界只对我们自己创建的 id 成立，对服务端回显的 id 不成立 ——
#: 截断会让「解析出来的 id」匹配不上任何 op，从而静默滑过标死那一步（R5 审计的中-4）。
_CK_BAD_ELEMENT_RE = re.compile(r"elementID\s*:\s*([A-Za-z0-9_]+)")

#: 从 CardKit 的 msg 里抓**内层码**的正则（R11-B2）。两个真机字面形状（2026-09-15 实测，
#: `probe_ck_stream_ops.py --capacity-codes`，两条臂各跑过两遍、字面一致）：
#:
#:   * 运行时 `create` 撞 200 墙（`append(panel)` 与 `insert_after(answer)` **同形**）::
#:
#:       code=300315 · msg='ErrMsg: msg: [element exceeds the limit], code: 300305; '
#:
#:   * 运行时 `create` 复用卡里已存在的 id（`panel_body`）::
#:
#:       code=300315 · msg='ErrMsg: msg: [ElementID panel_body: Code 1001: Duplicate ID], code: 300301; '
#:
#: 两条由此**确定**的结论（都是从这两条字面读出来的，不是推断；第 ③ 条是**已知风险面**，
#: 不是实测结论 —— 审计构造出 `[limit, Code: 300305: exceeded]` 这种形状会被同一正则吃掉，
#: 真机没有这个样本，所以只记录、不照着改）：
#:   ① `300315` 是**包装码**，真原因在 msg **尾部**的 `code: NNNNNN` ⇒ 所以取**最后一个**匹配；
#:   ② 方括号里的 `Code 1001` 是**描述码**（重复 id），它**不是**尾部的 `300301` ——
#:      正则 `\bcode\s*:` 恰好只吃尾部那一个（`Code 1001:` 的数字在冒号**前面**，形状不同）；
#:   ③ `\b` 是**有意的**：`card.create` 的 `230099` 里内层码写作 `ext=ErrCode: 11310;`
#:      （见 `cards.py`），`\b` 把这种**前缀粘连**挡在外面 —— `ErrCode` 属于另一套码空间，
#:      混进来会让「内层码」有两种口径。
_CK_INNER_CODE_RE = re.compile(r"\bcode\s*:\s*(\d+)", re.IGNORECASE)


class _CkOp(NamedTuple):
    """一次要发给飞书的元素写入。

    ``element_id`` 必须是**建实体时就存在**的那个（写不存在的 id 得 ``300313``，见
    ``docs/internal/plans/plan-v1.md`` 的 R0 结论）。``role`` 决定失败语义，不是装饰性字段。

    ``code`` 是**失败时**由 :meth:`_ld_ck_apply` 回填的服务端返回码（默认 ``None``）。
    ⚠️ 它是为了修 P1a 的类型错配：调用方原先把失败 op 当 ``_CkResult`` 调
    ``inner_code()`` ⇒ 写正文失败时抛 ``AttributeError``，具体元素与返回码一起丢。
    现在失败 op 通过 ``_replace(code=...)`` 带回返回码；成功/未写出时保持 ``None``。
    """

    element_id: str
    content: str
    role: str
    code: Optional[int] = None

    def fail_reason(self) -> str:
        """失败文案**必须点名角色**：三条文案互不相同，且各自带自己的 element_id。

        为什么强调：`_ld_stream_fail` 的告警是**进程级 30 秒限流** ⇒ 一帧里第二个失败的
        元素终生不留痕。文案里带 id 是唯一能区分「到底哪个元素死了」的线索（R1 审计 U4）。
        """
        what = {_CK_ROLE_ANSWER: "正文", _CK_ROLE_PANEL: "面板"}.get(self.role, "元素")
        return f"CardKit 写{what}元素失败（{self.element_id}）"


def _ck_plan(display: str, panel_text: str, elems: Sequence[str],
             footer_text: Optional[str] = None,
             panel_tools_text: str = "",
             streaming: bool = False) -> List[_CkOp]:
    """这一帧要写的元素列表（**按发送顺序**）。

    结构的唯一事实来源是 ``elems``（建实体时定下来的那份，之后只读）——所以「卡里没有的元素
    一个都不写」这件事是**由数据决定**的，不靠调用点上的 if。纯函数：单测可以直接锁
    「哪些元素、什么顺序、什么内容」，不必跑整条帧路径。

    R3 收窄版：面板是**两个**元素 —— ``panel_body``（推理块）与 ``panel_tools``（工具块），
    两者顺序与 `cards.panel_markdown` 的拼接顺序一致（先推理、后工具）。它们都进**同一个**
    装饰 batch（`_ck_split` 按 role 分流）⇒ 逻辑写次数一次都不增加。
    """
    ops: List[_CkOp] = []
    # 装饰先写、**正文最后写**（提交点在后）：上游按「最后一次**成功**发出的帧文本」记账
    # （`stream_consumer_fallback._visible_prefix`），正文最后落盘才能让「这一帧失败」
    # 等价于「正文没更新」——否则卡上已经有这一帧的正文，而核心以为可见前缀还停在前一帧，
    # 回落补发的尾部会把同一段话再说一遍（R1 审计的第③条，也是 `docs/internal/plans/plan-v1.md` 的 R1 交付项）。
    if _cards.CARDKIT_PANEL_BODY_ID in elems:
        ops.append(_CkOp(_cards.CARDKIT_PANEL_BODY_ID, panel_text or " ", _CK_ROLE_PANEL))
    if _cards.CARDKIT_PANEL_TOOLS_ID in elems:
        ops.append(_CkOp(_cards.CARDKIT_PANEL_TOOLS_ID, panel_tools_text or " ", _CK_ROLE_PANEL))
    if _cards.CARDKIT_FOOTER_ID in elems:
        # 页脚是**纯装饰**：钩子还没数据时 `footer_text` 是 None ⇒ 写空格占位
        # （元素建出来就必须有内容；空串在飞书那边有历史坑）。
        ops.append(_CkOp(_cards.CARDKIT_FOOTER_ID, footer_text or " ", _CK_ROLE_DECOR))
    if _cards.CARDKIT_ANSWER_ID in elems:
        # 流式中间帧没有正文时保留「正在生成…」占位，而不是写一个空格：
        # 空正文 + 折叠面板在真机上看像一张坏卡（2026-09-18 用户复测反馈）。
        # 收尾帧（streaming=False）仍写空格 —— 真的没有正文的回合不能永远停在占位。
        answer_text = _cards.answer_or_pending(display, streaming) or " "
        ops.append(_CkOp(_cards.CARDKIT_ANSWER_ID, answer_text, _CK_ROLE_ANSWER))
    return ops


def _ck_split(ops: Sequence["_CkOp"]) -> Tuple[List["_CkOp"], Optional["_CkOp"]]:
    """把一帧的 ops 拆成「一次 batch 里发的装饰」+「单独发的正文」。

    为什么这么拆（写入预算，R0 实测）：卡级写入上限按官方口径 10 次/秒，而帧节流窗口是
    0.25s ⇒ **每帧最多 2 次写**。装饰（面板 + 页脚）用**一次 `card.batch_update`** 承载，
    正文单独发一次 `card_element.content`（打字机只认这个通道的累进写入），正好 2 次。
    """
    decor = [op for op in ops if op.role != _CK_ROLE_ANSWER]
    answer = next((op for op in ops if op.role == _CK_ROLE_ANSWER), None)
    return decor, answer


def _log_ck_panel_write_failed_once() -> None:
    """CardKit 写**面板**元素失败的限流告警（60 秒一条）。

    为什么单列：正文元素先写成功了，这一条失败会让卡片停在「正文新、面板旧」的半更新态，
    而函数返回值是唯一判据 —— 没有日志的话，这种卡在排查时完全无迹可寻。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_panel_write_failed_once, "_at", 0.0) < 60.0:
        return
    _log_ck_panel_write_failed_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] CardKit 面板元素写入失败（正文已写成功）—— 这张卡会停在"
                   "「正文新、面板旧」的半更新态；本帧按失败处理，交核心回落")


def _log_ck_decor_write_failed_once(ops: Sequence["_CkOp"], code: int = 0,
                                    blamed: Optional[str] = None, msg: str = "") -> None:
    """装饰元素（面板/页脚）写失败的限流告警（60 秒一条）。

    为什么单列一条而不是并进面板那条：装饰失败**不 fail-open**（见 `_ld_ck_apply`），
    所以卡片会继续逐字长大、只是那一段装饰冻结 —— 这种「看起来正常但其实坏了」的形态
    必须留痕，否则真机上完全无迹可寻。

    ⚠️ **必须带上服务端的 ``msg``**（V4.1）：真机 2026-09-21 那次只留了 ``code=200770``，
    而这个码不在任何已知码表里 —— 真正的原因（``this UUID has been recently consumed``）
    只在 ``msg`` 里。码是分类、msg 才是事实，排查时少一个就得多跑一次真机。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_decor_write_failed_once, "_at", 0.0) < 60.0:
        return
    _log_ck_decor_write_failed_once._at = now  # type: ignore[attr-defined]
    ids = "、".join(op.element_id for op in ops)
    scope = (f"服务端点名的坏元素是 {blamed} ⇒ 只标死它" if blamed
             else "返回码没点名坏元素 ⇒ 整批标死（解析不出来不等于没坏）")
    logger.warning("[larkdeck] CardKit 装饰写入失败 code=%s（%s）msg=%r —— 本帧继续、"
                   "正文不受影响；标死：%s；%s；这些元素本回合内不再尝试，"
                   "收尾帧的整卡 patch 会补齐",
                   code, ids, str(msg or ""), scope,
                   "卡片会停在「正文在长、装饰冻结」的状态")


def _ck_create_wall(card: Mapping[str, Any]) -> Optional[str]:
    """建 CardKit 实体**之前**要过的两道墙：返回拒绝原因（``"字节"`` / ``"元素"``）或 ``None``。

    为什么两道都要（R2 补的，审计缺口）：patch 路径超预算会**分级丢装饰**（面板 → 页脚 → 裸卡），
    而 cardkit 的结构**建实体时定死、之后改不了** ⇒ 超了就是整张卡被飞书拒（`230099`/
    `300305`），这一帧什么都没有。两道墙的判据都必须是**飞书那侧的口径**：
      * 字节：``cards.card_bytes``（JSON 转义后的字节，见推论 13 的口径病）；
      * 元素：``cards.count_elements``（**递归**口径 —— 真机实测服务端就是数递归总数：
        递归 200 收下、204 拒收，码 `300305`；只数顶层会让「面板里塞了 200 个子元素」这种
        形状从闸门底下溜过去）。
    ⚠️ 这道墙**现在永远不会响**：实体卡的元素数仍然是**结构定死的 5 个**（正文 + 面板 +
    面板里**两个** markdown（推理块与工具块，R3 收窄版）+ 页脚）。留着它是**契约**：
    R3 完整版（每工具一行、运行时 `card_element.create`）会让元素数变成动态的，那时墙必须
    已经在位（`tests/test_units.py` 直接拿合成长卡验它，不依赖它今天会响）。
    """
    if _cards.card_bytes(card) > _cards.FEISHU_CARD_BYTE_LIMIT:
        return "字节"
    if _cards.count_elements(card) > _cards.FEISHU_ELEMENT_LIMIT:
        return "元素"
    return None


def _log_ck_over_budget_once(size: int) -> None:
    """CardKit 实体卡超过飞书硬上限的限流告警（60 秒一条）。

    cardkit 的结构建实体时定死、之后不能改 ⇒ 超预算就是整卡被拒（而不是像 patch 路径
    那样「优雅丢掉面板」）。这条日志是排查「这一帧怎么什么都没有」的唯一线索。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_over_budget_once, "_at", 0.0) < 60.0:
        return
    _log_ck_over_budget_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] CardKit 实体卡 %d 字节超过飞书实测硬上限 %d —— "
                   "不能像 patch 路径那样分级丢装饰（结构已定死），本帧 fail-open 交核心回落",
                   size, _cards.FEISHU_CARD_BYTE_LIMIT)


def _ck_reject_reason(res: "_CkResult") -> str:
    """一次 CardKit 写/建被拒的**人话原因**（按**内层码**分档，R11-B2）。

    为什么要有这个纯函数：`300315` 是**包装码**，同一个外层码下至少两种真原因（真机实测）——
    内层 `300305` = 元素数到顶、内层 `300301` = id 错（重复/格式）。两者的修法**相反**：
    前者是容量（要提前算预算），后者是**我们自己的 bug**（id 重了）。而这两种在旧代码里
    都会塌成同一句「CardKit 建实体/发实体卡失败」—— 故障归因就此消失。
    """
    if res.capacity_exceeded():
        return "元素数到顶（200 是递归口径的硬墙）"
    inner = res.inner_code()
    if inner == 300301:
        return "元素 id 有问题（重复或格式非法）"
    if inner is not None:
        return f"内层码 {inner}"
    return "内层码解析不出（msg 里没有可认的 `code:` 标签）"


def _log_ck_window_skip_once(elems: Sequence[str], used: int) -> None:
    """滑窗守卫跳过装饰批量时的限流 WARNING（60 秒一条）—— **绝不静默**（R11-B1）。

    为什么必须有：这一帧的**装饰**（面板/页脚）没有更新，而帧照旧返回成功 ——
    「看起来正常、其实少写了一块」正是本项目的头号失败形态。文案必须说清三件事：
    跳过了什么、窗口里已经有多少次写、以及**这些元素没有被记账**（下一帧会补写）。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_window_skip_once, "_at", 0.0) < 60.0:
        return
    _log_ck_window_skip_once._at = now  # type: ignore[attr-defined]
    ids = "、".join(elems)
    logger.warning("[larkdeck] 滑窗写入守卫：本帧装饰批量已让出（1 秒窗口内已写 %d 次 / 上限 %d）"
                   "—— 跳过的元素 %s **没有被记账**，下一帧会补写；正文不受影响、本帧照旧算成功",
                   used, _CK_WRITES_PER_SECOND, ids)


def _log_ck_reject_once(res: "_CkResult", where: str) -> None:
    """CardKit 写/建被拒的限流告警（60 秒一条）—— **确定性失败必须留痕**（R11-B2）。

    为什么单列一条：`_ld_ck_create` 失败以前是**静默 return None**（帧路径只说一句
    「CardKit 建实体/发实体卡失败」），而「容量满」与「id 错」是两种完全不同的病：
    本地闸门 `_ck_create_wall` 用的是**本地**递归计数，一旦它与服务端口径漂移
    （Phase C 的动态元素正是这种情形），唯一能留下凭据的就是这一行。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_reject_once, "_at", 0.0) < 60.0:
        return
    _log_ck_reject_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] CardKit %s 被服务端拒：code=%s · 原因=%s —— "
                   "**确定性失败：不重试**（原样重发必然同样失败），本帧交核心回落（fail-open）；"
                   "原始 msg=%s", where, res.code, _ck_reject_reason(res), (res.msg or "")[:160])


def _log_ck_summary_failed_once(code: int) -> None:
    """`card.settings`（会话列表预览）写失败的限流告警（60 秒一条）——绝不静默。

    它坏了**不影响卡片内容**（只是列表里那行预览停留在旧文字），所以按 `DEAD` 处理：
    本回合不再试，而且必须留痕 —— 「看起来一切正常、其实某一项悄悄失效」是本项目的头号形态。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_summary_failed_once, "_at", 0.0) < 60.0:
        return
    _log_ck_summary_failed_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] CardKit 会话预览（summary）写入失败 code=%s ⇒ 本回合不再尝试；"
                   "卡片内容不受影响，只是会话列表里那行预览停在旧文字", code)


def _log_ck_revive_once(code: int) -> None:
    """「到期续命成功」的限流告警（60 秒一条）——**绝不静默**（v0.7.20）。

    续命之后用户看到的东西**几乎不变**（面板、子面板、打字机都在），只有日志能证明
    这一帧曾经走到过「元素通道到期 ⇒ 整卡 patch 救回」。没有这条，出问题时无从下手。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_revive_once, "_at", 0.0) < 60.0:
        return
    _log_ck_revive_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] 元素通道到期（code=%s）⇒ 已用**结构化整卡 patch 续命**"
                   "（面板/子面板/打字机保留，继续走元素车道）", code)


def _log_ck_degrade_once(code: int) -> None:
    """「卡级死法 ⇒ 转 patch 车道」的限流告警（60 秒一条）——绝不静默。

    为什么必须留痕：降级之后**用户看到的东西不变**（还是同一张卡），只是不再逐字 ——
    这正是本项目最怕的那类「看起来正常、其实换了实现」的形态。这条日志是唯一的线索。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_degrade_once, "_at", 0.0) < 60.0:
        return
    _log_ck_degrade_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] CardKit 元素通道拿到卡级死法（code=%s）⇒ 本回合**降级为整卡 patch**"
                   "续写同一张卡（不另建卡、不丢消息），代价是没有逐字打字机", code)


def _log_withdrawn_once(code: int) -> None:
    """「这张卡被撤回/删了」的限流告警（60 秒一条）——绝不静默。

    R0 的 P4 实测：元素写入对撤回**无感**（删掉消息后写元素照样 `code=0`），**只有整卡写入**
    会报 `230011`。所以这条守卫只可能在整卡写入路径上生效 —— 留痕是为了说明
    「卡片不见了不是我们丢消息，是这条消息被撤回了」。
    """
    now = time.monotonic()
    if now - getattr(_log_withdrawn_once, "_at", 0.0) < 60.0:
        return
    _log_withdrawn_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] 这张卡的消息已被撤回/删除（code=%s）⇒ 标死它并清掉追踪，"
                   "**不再往这条 message_id 写**（要不要重新发一条由核心的回落决定）", code)


def _log_ck_elements_over_once(count: int) -> None:
    """CardKit 实体卡元素数超过飞书硬上限的限流告警（60 秒一条）。

    与字节那条**分开**：两者的修法完全不同（字节 ⇒ 少装内容；元素 ⇒ 少建结构），
    合一条日志会让「到底撞了哪道墙」看不出来。
    """
    now = time.monotonic()
    if now - getattr(_log_ck_elements_over_once, "_at", 0.0) < 60.0:
        return
    _log_ck_elements_over_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] CardKit 实体卡 %d 个元素超过飞书实测硬上限 %d（**递归**口径）"
                   "—— 结构建实体时定死、之后改不了，本帧 fail-open 交核心回落",
                   count, _cards.FEISHU_ELEMENT_LIMIT)


def _log_no_colour_once() -> None:
    """「中止重绘这次没能带上状态色」的限流告警（60 秒一条）——绝不静默。"""
    now = time.monotonic()
    if now - getattr(_log_no_colour_once, "_at", 0.0) < 60.0:
        return
    _log_no_colour_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] 中止重绘**没有带上状态色**：正文大到让状态小面板装不下了"
                   "（那张卡贴着飞书卡片字节硬上限）—— 卡片内容仍会更新，只是边框不变色")


def _log_note_text_skipped(size: int, raw_size: int) -> None:
    """正文太大、无法为「中止重绘」保留 —— 限流告警（60 秒一条），绝不静默。

    ``size`` 是**判据口径**（JSON 转义后字节，见 :func:`_card_body_bytes`），
    ``raw_size`` 是原始 utf-8 字节。**两个数都要打**：第七路审计抓到过这里传的是 `len(body)`
    （字符数），打出「正文 14000 字符超过 40000 字节预算」这种像阈值算错了的日志；
    第九路审计又指出换口径后只打一个数会让「原始 126900 却报 127202」看着像 bug。
    这条日志是「卡片为什么不变色」的唯一线索，口径必须自洽且说得清。
    """
    now = time.monotonic()
    if now - getattr(_log_note_text_skipped, "_at", 0.0) < 60.0:
        return
    _log_note_text_skipped._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] 正文 %d 字节（JSON 转义后；原始 %d 字节）超过 %d 字节预算，"
                   "未为「中止重绘」保留副本 —— 若本回合掉过 native，"
                   "/stop 时这张卡不会变成中止色",
                   size, raw_size, _MAX_TRACKED_TEXT)


def _log_degrade_once(tier: str, elements: int = 0, size: int = 0) -> None:
    """卡片降载日志 —— **限流**：60 秒最多一条。

    降载是在每个流式帧上判定的，不限流的话超预算期间每秒会刷 4 条
    （本项目自己的约定是诊断日志必须限流，见 _log_empty_panel_once）。

    ``elements`` 是这张卡递归数出来的元素数（飞书硬上限 200，真机实测 202 就被
    ``230099/11310`` 拒）。必须打出来：光看档位名分不出降载是**字节**触发的还是
    **元素数**触发的，而两者的处置完全不同（后者要收轮数 / 步数，不是收长度）。

    ``size`` 是这张卡的 utf-8 字节数（与软预算一起打）—— 第八路审计指出：只打
    「元素 1/200」读起来像「还有很大余量」，看不出到底撞的是哪堵墙。
    """
    now = time.monotonic()
    if now - getattr(_log_degrade_once, "_at", 0.0) < 60.0:
        return
    _log_degrade_once._at = now
    logger.warning("[larkdeck] 卡片降载：档位=%s · 元素 %d/%d · 字节 %d/%d"
                   "（正文不截断；若仍发不出会回落官方分块）",
                   tier, elements, _cards.FEISHU_ELEMENT_LIMIT, size,
                   _cards.CARD_BYTE_BUDGET)


def _ld_trace_id(card_ref: Any) -> str:
    """**本卡短码** —— 取 ``message_id`` / ``card_id`` 的后 6 位（R11-C2）。

    为什么是后 6 位而不是整个 id：它的用途只有一个是「**把用户截图和日志对齐**」
    —— 印在卡片页脚上、同一串也进每回合自检行，人眼抄 6 位不会抄错，日志里 grep 也够唯一。
    ⚠️ 它**不是**安全凭据（id 本身在飞书里是本会话可见的），别拿它当鉴权用。
    """
    return str(card_ref or "")[-6:]


def _log_turn_selfcheck(chat_id: str, transport: str, frames: int,
                        strips: int = 0, trace: str = "") -> None:
    """**每回合一条自检汇总**（60 秒限流）：把「这次卡片到底长没长全」变成机器可读。

    ⚠️ 为什么必须有（2026-09-14 的教训）：面板为空 / 页脚不显示 / 账本「累计 0 帧」这三个
    症状，**用户看得见、日志里却一个字都没有** —— 于是只能靠「让用户再发一条消息、再截个图」
    来判定，而那是**在消耗用户的时间**。这一行把三件事一次性写进日志，任何人（包括我）
    读日志就能判定，不需要眼睛，也不需要用户复现。

    字段全部取自**只读**快照：`panel.diagnose()`（会话桶与内容）与 `context.status_snapshot()`
    （写卡帧数）。判据是「有没有内容」，不是「内容对不对」——内容对不对由单元测试与真机探针管。

    ``strips``（R11-A7）是「本回合有多少帧**真的剥掉了核心叠加的工具进度块**」：这个数
    只有真机回合才可能非 0（核心的进度行由 `display.tool_progress` 决定，默认飞书档位是
    `"new"`），所以它是**正文净化在真机上确实生效**的唯一凭据（卡片本身读不回来）。
    """
    now = time.monotonic()
    if now - getattr(_log_turn_selfcheck, "_at", 0.0) < 60.0:
        return
    _log_turn_selfcheck._at = now          # type: ignore[attr-defined]
    try:
        info = _panel.diagnose(chat_id)
        snap = _context.status_snapshot() or {}
    except Exception:
        logger.debug("[larkdeck] 回合自检汇总失败", exc_info=True)
        return
    panel_ok = bool(info.get("rounds") or info.get("tools"))
    try:
        footer_text = LarkDeckMixin._ld_frame_footer({"chat_id": chat_id}) or ""
    except Exception:
        footer_text = ""
    logger.info(
        "[larkdeck] 回合自检：面板=%s（rounds=%s tools=%s）· 页脚=%s（%s）· 写卡帧数=%s · "
        "传输=%s · 本回合帧=%s · 正文剥进度=%s · 卡片=%s · 会话桶=%s",
        "有" if panel_ok else "无", info.get("rounds"), info.get("tools"),
        "有" if footer_text else "无", footer_text[:40] or "空",
        snap.get("frame_ok_count"), transport, frames, strips, trace or "无",
        info.get("buckets"))


def _log_empty_panel_once(chat_id: str = "") -> None:
    """面板为空时记一条限流 INFO **外加一份只读诊断**（60 秒最多一条）。

    ⚠️ 为什么必须带上 `chat_id` 并打**数字**（2026-09-14 真机踩到）：这个函数以前只写
    「面板无数据（钩子未写入或已清空）」—— 而「面板为空」有**两种成因、修法相反**：
    ① 这个 chat 绑定到了**另一个（空的）会话桶**；② 桶被**反复清空**（`_touch_locked`
    把每次钩子事件都判成「换了回合」⇒ rounds/tools 清零）。只有症状、没有数字时，
    排查只能靠猜，而猜错方向等于白改一通。`panel.diagnose()` 是**只读**快照，代价可忽略。
    """
    now = time.monotonic()
    if now - getattr(_log_empty_panel_once, "_at", 0.0) < 60.0:
        return
    _log_empty_panel_once._at = now
    logger.info("[larkdeck] 面板无数据（钩子未写入或已清空）")
    try:
        info = _panel.diagnose(chat_id)
        logger.info(
            "[larkdeck] 面板为空 · 诊断：chat=%s · 绑定会话=%s（桶存在=%s）· 选中会话=%s · "
            "该桶 rounds=%s tools=%s reasoning_len=%s turn=%s · 进程内共 %s 个会话桶",
            info.get("chat"), info.get("bound_session") or "（无）",
            info.get("bound_state_exists"), info.get("selected_session") or "（无）",
            info.get("rounds"), info.get("tools"), info.get("reasoning_len"),
            info.get("turn_id"), info.get("buckets"))
    except Exception:
        logger.debug("[larkdeck] 面板诊断失败", exc_info=True)


def generation_snapshot_line() -> str:
    """R11-A1：一行**机器可读**的世代快照（启动自检旁边打）。

    真机实测「同一进程里插件被加载两遍」，而这件事的两个关键问题——**哪一份是活的**、
    第二遍是同一个 manager 还是两个——在日志里原本只能靠时序推断（`Plugin discovery complete`
    出现两次 + 启动自检打印两遍，还容易被别的插件淹没）。这一行把它变成能读的数字：

    ``模块=<名字>#<id> · 加载序号=N · manager=<id> · home=<路径> · 钩子回调数={...}``

    * **加载序号**（`panel.load_seq()`）：1 = 第一世代；**≥2 就说明世代更替真的发生了**，
      而且同一份日志里两行不同的序号能直接指出「谁先谁后」；
    * **模块 id**：`#140234` 这种数字，两份模块对象一眼可分；
    * **manager id / home**：两个不同的 id ⇒ 是**两个 manager**（按 home 分身），
      与「同一个 manager 里重复加载」是两种病、修法不同；
    * **钩子回调数**：同一个 manager 里我们那 7 个钩子只该各一份；出现 2 份才是真的重复订阅。

    只读、不抛（`compat.manager_snapshot()` 取不到就只少几个字段，不许让自检失败）。
    """
    parts = [f"模块={__name__}#{id(sys.modules.get(__name__))}",
             f"加载序号={_panel.load_seq()}",
             f"（进程内最新={_panel.latest_load_seq()}）"]
    try:
        snap = _compat.manager_snapshot()
    except Exception:
        snap = {}
    if snap:
        raw_hooks = snap.get("hooks") or {}
        ours = {k: v for k, v in raw_hooks.items() if k in _compat.OBSERVED_HOOKS}
        parts.append(f"manager={snap.get('manager')}")
        parts.append(f"home={snap.get('home') or '（读不到）'}")
        # ⚠️ 「读不到」与「一个都没有」必须分开说（否则排障时会拿「空」当「没挂上」，
        # 或者更糟：拿「没挂上」当「读不到」而放过一次真的静默失灵）。
        if not raw_hooks:
            parts.append("钩子回调数=读不到")
        else:
            parts.append(f"钩子回调数={ours or '（我们订阅的一个都没有）'}")
    else:
        # 不在 Hermes 环境里（单测）——如实说，别编一个数字
        parts.append("manager=读不到（不在 Hermes 环境里）")
    return " · ".join(parts)


def _log_generation_snapshot() -> None:
    """把世代快照打进日志（启动自检旁边）。诊断失败绝不影响自检结论。"""
    try:
        logger.info("[larkdeck] 世代快照：%s", generation_snapshot_line())
    except Exception:  # pragma: no cover - 防御性
        logger.debug("[larkdeck] 世代快照打印失败", exc_info=True)


def _remember_selfcheck(ok: bool, detail: str) -> None:
    SELFCHECK["ok"] = ok
    SELFCHECK["detail"] = detail
    if ok:
        logger.info("[larkdeck] 启动自检通过：%s", detail)
    else:
        # 自检失败必须响亮：否则用户会以为卡片在跑，实际还是内置纯文本。
        logger.error("[larkdeck] 启动自检失败：%s（卡片不会生效，飞书仍是纯文本）", detail)
    _log_generation_snapshot()
    # V085：启动时就把「有没有同名目录在遮蔽我」说出来（没有遮蔽时完全安静）。
    _log_shadow_scan()


# --------------------------------------------------------------------------- #
# 覆盖层
# --------------------------------------------------------------------------- #
def _ld_theme() -> str:
    """当前生效主题名；认不出的配置值退回 neutral 并**限流留痕**（审计 C2）。

    为什么不能静默：用户把 `theme` 写成笔误（`ap_late`）时，卡片观感会退回旧符号，
    但没有任何信号说明「是你配错了」还是「主题功能坏了」—— 这正是本项目最忌讳的
    静默失灵。日志限流复用 `_log_*_once` 的既定手法（60 秒一条），不在每帧热路径刷。
    """
    raw = _cfg_raw("theme")
    name = _cards.theme_name(raw)
    try:
        text = str(raw or "").strip().lower()
    except Exception:                           # pragma: no cover - 防御性
        text = ""
    if text and text != name:
        _log_theme_once(raw, name)
    return name


def _log_theme_once(raw: Any, fallback: str) -> None:
    now = time.monotonic()
    if now - getattr(_log_theme_once, "_at", 0.0) < 60.0:
        return
    _log_theme_once._at = now  # type: ignore[attr-defined]
    try:
        shown = repr(raw)
    except Exception:                           # pragma: no cover - 防御性
        shown = type(raw).__name__
    logger.warning("[larkdeck] theme=%s 不是可用主题，已退回 %s（可选：neutral / ap_lite / "
                   "ap_bubble）", shown, fallback)


def _panel_has_data(chat_id: str) -> bool:
    """这条消息**此刻有没有过程数据**（工具 / 推理轮 / 推理正文）。

    **只服务静态回退车道**（`send()` / `edit_message()`，见 `_ld_render_card`）：系统提示、
    命令回复这类「不是某一回合的卡片」带一个「点开什么都没有」的 `执行详情` 面板是冗余
    （用户 2026-09-21 反馈 #4）。

    ⚠️ **回合卡（native 帧 / 终态 patch / 切卡封旧卡 / `/stop` 重绘）不许用它摘面板** ——
    那些卡的面板是**状态色的唯一载体**（`card_status_header` 默认关）：没有过程数据时也要留住，
    否则「状态改了、卡片没变、还不报错」（`test_stop_redraw_paints_an_empty_turn_yellow`
    就是这条用户口径）。2026-09-21 终审 A 建议把这条判据也用到那三处终态写上；**未采纳**，
    分歧与理由记在 `docs/internal/audits/v0.7.2/audit-round1.md` 第七节。

    ⚠️ **中间帧更不能用它**：卡片结构在建实体那一刻定死，中途摘面板 = 之后的工具行没有落脚处。
    """
    snap = _panel.snapshot(chat_id) or {}
    return bool(snap.get("tools") or snap.get("rounds") or snap.get("reasoning"))


def _log_outbound(kind: str, chat_id: str, text: str, message_id: str = "") -> None:
    """**出站留痕**（P5 可观测性）：记录「这一条到底以什么形态发出去的」。

    为什么必须有（2026-09-21 审计 B）：用户反馈「卡片和灰色气泡同时出现」时，日志里
    **无法证明**某条消息是不是被回落成纯文本 —— 内核那条 `send()` 出口没有我们自己的留痕，
    于是「不再重复发送」这条验收不可证伪。现在每次 `send()` 出站（卡片 / 纯文本回落）
    都留一行带**内容前置**与**消息号**的记录，可直接 grep。限流 30 秒一条；kind ∈ {card, text}。
    """
    now = time.monotonic()
    key = f"outbound-{kind}-{chat_id}"
    if now - float(_OUTBOUND_LOGGED.get(key) or 0.0) < _OUTBOUND_LOG_INTERVAL_S:
        return
    # 陈旧键清理（审计 C2：`(kind, chat)` 无界增长 + 长窗口会把证据压住）：只留最近一圈，
    # 超过 4× 窗口的键直接丢掉 —— 它们再也不可能命中限流，留着只是内存。
    for stale, stamp in list(_OUTBOUND_LOGGED.items()):
        if now - float(stamp or 0.0) > _OUTBOUND_LOG_INTERVAL_S * 4:
            _OUTBOUND_LOGGED.pop(stale, None)
    _OUTBOUND_LOGGED[key] = now
    head = " ".join(str(text or "").split())[:40]
    logger.info("[larkdeck] 出站=%s chat=%s mid=%s 前置=%r", kind, chat_id, message_id, head)


#: 出站留痕的限流窗口（秒）。**抽成常量**是为了让门禁能钉住它（审计 C2 的 G3：
#: `< 30.0` 改成 `< 3600.0` 时五门禁全绿 —— 而 1 小时的窗口会让「每次出站留一行」不可证伪）。
_OUTBOUND_LOG_INTERVAL_S = 30.0

#: 出站留痕的限流戳（key -> monotonic）
_OUTBOUND_LOGGED: Dict[str, float] = {}


#: `send()` 回合判定的限流留痕（chat -> monotonic）：P4 真机用日志复核「真实终稿有标记 /
#: 系统提示无标记」，不让分类器黑盒化。
_LD_TURN_DECISION_LOGGED: Dict[str, float] = {}


def _log_turn_decision_once(chat_id: str, turn_card: bool, guarded: bool,
                            metadata: Optional[Dict[str, Any]]) -> None:
    """限流 30s 记录一次 `send()` 的回合判定证据（只记**相关键名**，不记内容）。"""
    now = time.monotonic()
    key = str(chat_id or "")
    if now - _LD_TURN_DECISION_LOGGED.get(key, 0.0) < 30.0:
        return
    _LD_TURN_DECISION_LOGGED[key] = now
    if len(_LD_TURN_DECISION_LOGGED) > 256:                 # 有界（B3/A3：不能长跑积累）
        cutoff = now - 30.0
        for k in [k for k, v in _LD_TURN_DECISION_LOGGED.items() if v < cutoff]:
            _LD_TURN_DECISION_LOGGED.pop(k, None)
    try:
        md = metadata if isinstance(metadata, dict) else {}
        keys = sorted(k for k in md if k in ("notify", "expect_edits", "_interim_send",
                                             "reply_to_message_id", "thread_id"))
    except Exception:                                   # pragma: no cover - 装饰，绝不抛
        keys = []
    logger.info("[larkdeck] send 判定 turn=%s guarded=%s keys=%s", turn_card, guarded, keys)


#: v0.7.3 定版：**已知系统提示前缀**（负清单）。这些消息走 `adapter.send()` 且没有回合语义；
#: 来源可枚举（gateway/run_notifications.py、run_shutdown.py、run_busy.py、run_turn.py、
#: session_stall.py、cron/scheduler_prompt.py、后台进程 watcher 文案）。匹配前先剥
#: U+FE0F（VS16）：上游同一通知存在 `♻ Gateway` 与 `♻️ Gateway` 两种写法（D1 实测漏网）。
#: 未命中清单的 outbound 一律按回合（保真终稿/非 native 回落）；新系统提示必须先登记，
#: 再靠 P4 `send 判定 turn=` 日志确认没有漏网。
_LD_SYSTEM_NOTICE_PREFIXES: Tuple[str, ...] = (
    "♻ Gateway", "⚠ Gateway", "⚠ Session database",
    "✅ Hermes update", "❌ Hermes update", "⚠ Cron job",
    "✅ Background task", "❌ Background task", "[Background process", "[IMPORTANT:",
    # V084（B 路 2）：`gateway/run_notifications.py:2000` 的**长任务仍在跑**提示
    # （`⏳ Background task still running — \`cmd\``）早先没登记 ⇒ 被判成回合卡 ⇒
    # `send()` 非预览 ⇒ 判据第 1 条 ⇒ 卡上写「✅ 已完成」（既有缺陷，不是 P1 回归；
    # 但本批主题就是"不许撒谎"，一并收口）。
    "⏳ Background task",
    # V084（B′ 路 10）：`tools/process_registry_notifications.py` 的异步委派通知族
    # （`[ASYNC DELEGATION COMPLETE — …]` / `… BATCH COMPLETE — …` / `… TASK FAILED — …`）
    # 同样不是回合卡；它们都以这个前缀开头 ⇒ 一条前缀覆盖三族（字面量已在核心源码确认）。
    "[ASYNC DELEGATION",
    "⏳ Gateway", "⚕ **Update needs your input:**", "◐ Session reset",
    "⚠ Agent session", "⚠ Context compression aborted",
    "ℹ Configured compression", "ℹ Context compression deferred",
    "📬 No home channel", "⚠ Subagent",
    "⏳ Goal", "⏸ Goal", "🚫 Goal", "✓ Goal",
    # gateway/run_busy.py:600-631 的「忙碌提示」：没有 _interim_send 标记，靠字面前缀。
    "⏩ Steered", "↪ Redirected", "⏳ Subagent working",
    "⏳ Compressing context", "⏳ Queued for the next turn", "⚡ Interrupting current task",
    # v0.7.4：Hermes 本地化**命令回复**头。上游 notify=True 也是真实终稿的通用标记，
    # 不能据此判非回合，只能登记可枚举的 header 字面量（中英逐条对照 locales）。
    # ⚠️ 只登记「emoji/标记 + 具体短语」；裸词走 _LD_SYSTEM_NOTICE_LINES 整行相等。
    "✨ 会话已重置", "✨ 新会话已启动", "✨ Session reset", "✨ New session started",
    "🔄 **技能已重新加载**", "🔄 **Skills Reloaded**",
    "❌ 技能重新加载失败", "❌ Skills reload failed",
    "🔄 **MCP 服务器已重新加载**", "🔄 **MCP Servers Reloaded**",
    "🟡 已取消 /reload-mcp", "🟡 /reload-mcp cancelled",
    "⚠️ **确认 /reload-mcp**", "⚠️ **Confirm /reload-mcp**",
    "❌ MCP 重新加载失败", "❌ MCP reload failed",
    "📋 **已命名会话**", "📋 **Named Sessions**", "⚠️ /resume blocked",
    "🧠 **推理设置**", "🧠 **Reasoning Settings**",
    "🧠 ✓ 推理强度已设置", "🧠 ✓ Reasoning effort set to",
    "🧠 ✓ 已清除本会话的推理覆盖", "🧠 ✓ Session reasoning override cleared",
    "⚡ 已停止。", "⚡ Stopped.",
    "♻ 正在重启网关", "♻ Restarting gateway",
    "🃏 larkdeck v", "🃏 LarkDeck v",
    # 审计 A 2026-09-23：同族高置信 header（均带 emoji/标记或命令专有词，非裸词）。
    "🧠 ✓ 推理显示：", "🧠 ✓ Reasoning display:",
    "⚠️ 未知参数：`", "⚠️ Unknown argument: `",
    "⚠️ 不支持 `/reasoning", "⚠️ `/reasoning reset --global`",
    "⏳ 正在等待", "⏳ Draining", "⏳ 网关重启", "⏳ Gateway restart",
    "✏️ 已设置会话标题", "✏️ Session title set",
    # v0.7.21 纵深防御：内核「后台自我改进回顾」通知（`display.review.summary_callback`）。
    # 它正常带 `_interim_send=True`（第 1 条判据就拦住），但这条前缀是**第二道闸**：
    # 万一上游改版不再带标记，它也不会被误判成回合卡（否则卡上会多出一个 ✅ 页脚）。
    "💾 自我改进回顾", "💾 Self-improvement review",
    "📎 运行时页脚：", "📎 Runtime footer:",
    "已切换模型为 `", "Model switched to `",
    "当前：`", "Current: `",
    "✅ 命令已批准", "✅ Command approved",
    "❌ 命令已拒绝", "❌ Command denied",
)

#: v0.7.4：纯词命令回复（没有 emoji 标记）只允许**整段文本完全相等**（trim 后），避免把
#: 以相同词开头、后面还有正文的真实模型终稿误判成非回合（真终稿误判后 edit_message 会沿用
#: turn_card=False，不可逆）。多行模板（如 resume 的「未找到已命名的会话。\n使用 …」）不在此表，
#: 如实登记为残余漏网，等结构信号或后续批次。
_LD_SYSTEM_NOTICE_LINES: Tuple[str, ...] = (
    "会话数据库不可用。", "Session database not available.",
    "没有可停止的活跃任务。", "No active task to stop.",
)

#: ⚠️ `gateway/run_notifications.py::_send_update_output` 的更新块以 ``` 开头；**故意不登记**：
#: 真实答案也常以代码块开头，按内容前缀会误杀真终稿。这条边界写进 README「已知限制」，
#: 由 P4 `send 判定 turn=` 日志观察是否真的在 Feishu 上成为用户可见噪声。


def _ld_is_system_notice(content: str) -> bool:
    """内容是否命中已知系统/命令提示（只看首行；VS16 归一后匹配）。

    两类判据（v0.7.4）：
      * ``_LD_SYSTEM_NOTICE_PREFIXES``：header 前缀，``startswith``；
      * ``_LD_SYSTEM_NOTICE_LINES``：无 emoji 的纯词回复，首行**完全相等**才命中
        （避免真实终稿以相同词开头被误杀）。
    """
    text = str(content or "").lstrip().replace("\ufe0f", "")
    lines_norm = tuple(p.replace("\ufe0f", "") for p in _LD_SYSTEM_NOTICE_LINES)
    if text.strip() in lines_norm:
        return True
    return text.startswith(tuple(p.replace("\ufe0f", "") for p in _LD_SYSTEM_NOTICE_PREFIXES))


#: V083（v0.7.24）：billion-context 注入的 ACP 回执 marker 是**非回合中间消息**
#: （`_interim_send=True`），以前会被 `send()` 的非回合分支渲染成一张独立卡（真机
#: `📦 [ACP] Compressed …` 红框 + 带「回复某人」）。判据必须**图标白名单 + `[ACP]`
#: + 空格**三件齐全：只看图标会吞掉「真实回答以 📦 开头」，只看裸 `[ACP]` 子串会误伤正文。
#: ⚠️ 9 个图标**逐个**带 `\ufe0f?`（T5-U1）：真机复制文本里 emoji 常带 VS16（`📦️`），
#: 只在 🗄/♻/✂ 上加会让另外 6 个图标漏网（实测 `📦️ [ACP] …` 的 removed=0）。
_LD_ACP_LINE_RE = re.compile(r"^[ \t]*(?:📦\ufe0f?|📤\ufe0f?|🔍\ufe0f?|📊\ufe0f?|🗄\ufe0f?|♻\ufe0f?|✂\ufe0f?|🫧\ufe0f?|❌\ufe0f?)[ \t]*\[ACP\][ \t]+[^\n]*$")
#: `📊 [ACP] acp_status result…` 是**多行报告**的头（聚合压缩状态）。整条 fail-open：
#: 剥掉标题只会留下无头报告体，比不过滤更糟。判据是**前缀**（T5-U6）：真机还会出现
#: 同行带内容的变体（`… result: blocks: 3`），只认精确整行会把整条报告吞掉。
_LD_ACP_STATUS_HEAD_RE = re.compile(
    r"^[ \t]*📊\ufe0f?[ \t]*\[ACP\][ \t]+acp_status\b")


def _ld_strip_acp_notice(content: Any) -> Tuple[str, int, bool]:
    """逐行剥离 ACP 回执 marker → ``(清理后正文, 移除行数, 是否 acp_status 块)``。

    * marker-only（含两枚连排）⇒ 清理后为空串，调用方**丢弃整条消息**；
    * marker + 模型旁白 ⇒ 只剥 marker 行，旁白照常走后面的卡片/纯文本路径；
    * `acp_status` 报告块 ⇒ ``(原文, 0, True)``：整条 fail-open（含前面可能有的 marker 行）。
    """
    text = str(content or "")
    lines = text.splitlines()
    if any(_LD_ACP_STATUS_HEAD_RE.match(line) for line in lines):
        return text, 0, True
    kept = [line for line in lines if not _LD_ACP_LINE_RE.match(line)]
    return "\n".join(kept).strip(), len(lines) - len(kept), False


#: V075：上游长任务心跳的稳定字面量（`gateway/run_turn.py`，默认 mode）。
#: generic 模式的文案来自 `_generic_status_phrase`，没有可枚举前缀，本批次不识别；
#: 这条限制写进 README「已知限制」，等上游给独立 metadata 标记后再收口。
_LD_WORKING_PREFIX = "⏳ Working — "

#: V083（v0.7.24）：17 套 locale 的 `working_heartbeat` label（`locales/*.yaml`）。
#: 白名单是判据：认不出的形状**不**当心跳（inactivity warning / commentary / 真实回答
#: 都不能被吞）。上游改词或新增 locale 时退化为「普通中间卡」，并留一条限流日志。
_LD_HB_LABELS = (
    "正在处理", "處理中", "作業中", "작업 중", "Работаю", "Працюю", "يعمل",
    "Ag obair", "Al lavoro", "Arbeite", "Çalışıyor", "Dolgozom",
    "En cours", "Trabajando", "Trabalhando", "Working", "Werk",
)
#: V083：分钟单位（同上）。`45%` / `10 s` / `3 minimum` 不在表里 ⇒ 不是心跳。
_LD_HB_MINUTE_UNITS = (
    "minutes", "minute", "mins", "分钟", "分鐘", "Min.", "min", "分", "분",
    "мин", "хв", "دقيقة", "nóim", "dk", "perc",
)
_LD_HB_LABEL_RE = "|".join(re.escape(x) for x in sorted(_LD_HB_LABELS, key=len, reverse=True))
_LD_HB_UNIT_RE = "|".join(re.escape(x) for x in sorted(_LD_HB_MINUTE_UNITS, key=len, reverse=True))
#: `⏳ {label} — {n} {unit}[ — {rest}]`：en/em dash 1~2 个，数字与单位之间允许无空格
#: （ko/ja/zh 模板都没有）。结尾的 `(?=…)` 挡住 `min` 吃掉 `minimum` 的前缀。
_LD_HB_HEAD_RE = re.compile(
    rf"^\s*⏳\ufe0f?\s*(?:{_LD_HB_LABEL_RE})\s*[—–]{{1,2}}\s*(?P<mins>\d+)\s*"
    rf"(?:{_LD_HB_UNIT_RE})(?=\s|$|[—–])(?:\s*[—–]{{1,2}}\s*(?P<rest>.+))?$",
    re.IGNORECASE,
)
_LD_HB_ITER_RE = re.compile(r"^iteration\s+(?P<n>\d+)(?:/\d+)?\s*(?:,\s*(?P<rest>.*))?$")
#: V083/T5-U2：简/繁轮数解析。⚠️ 事实边界：上游 17 套 locale **都**本地化了
#: `display.iteration_progress`（ja イテレーション / ko 반복 / de Iteration / ar التكرار…），
#: 但本版只解析 zh / zh-hant / en 三种；其它 locale 的轮数词认不出，活动原文也认不出
#: （`_ld_hb_phase` 退 `hb.working`，de `Iteration 12` 还因本行下面的 `re.search` 无
#: IGNORECASE 拿不到）⇒ 卡面只剩「⏳ 处理中」，**连工具名一起丢**。这是「识别 17 locale、
#: 归一化只覆盖中/繁/英」的已知差异，别写成「所有语言都支持」。
_LD_HB_ITER_ZH_RE = re.compile(
    r"^第\s*(?P<n>\d+)(?:/\d+)?\s*(?:轮迭代|輪)\s*(?:[,，]\s*(?P<rest>.*))?$")
#: V083：**只看形状**的观测正则 —— 「像心跳但没认出来」要留一条限流日志，
#: 否则上游新增 locale / 改词时插件静默退化成「每拍一张新卡」，无从排查。
_LD_HB_SHAPE_RE = re.compile(r"^\s*⏳\ufe0f?\s*\S.*?[—–]{1,2}\s*\d+\s*\S+")


def _ld_hb_text(content: Any) -> str:
    """心跳原文归一：去首尾空白 + 去 VS16（emoji 变体选择符）。"""
    return str(content or "").strip().replace("\ufe0f", "")


def _ld_looks_like_heartbeat(text: str) -> bool:
    """V083：形状像上游心跳（`⏳ … — N 单位`）—— 只用于「认不出也留痕」。"""
    return bool(_LD_HB_SHAPE_RE.match(str(text or "")))


def _ld_hb_match_head(content: Any) -> bool:
    """V083：结构化心跳判据本体（label/unit 白名单；轮数宽窄交给 `_ld_hb_parse`）。"""
    return bool(_LD_HB_HEAD_RE.match(_ld_hb_text(content)))


def _ld_is_working_heartbeat(content: str,
                            metadata: Optional[Dict[str, Any]] = None) -> bool:
    """V075/V083：上游长任务心跳（`_run_agent_notify_long_running`）的结构化指纹。

    只认 ``_interim_send=True`` + 17 套 locale 的 ``⏳ {label} — {n} {分钟单位}``；
    **绝不**用 ``notify``，也绝不把全部 ``_interim_send`` 一刀切 —— inactivity warning、
    commentary、审批提示都带同一标记，必须保持 v0.7.4 行为。
    """
    md = metadata if isinstance(metadata, dict) else {}
    if md.get("_interim_send") is not True:
        return False
    is_head = _ld_hb_match_head(content)
    if not is_head:
        text = _ld_hb_text(content)
        if _ld_looks_like_heartbeat(text):
            _log_body_diag_once(
                "hb-unrecognized",
                "[larkdeck] 未识别的心跳形状：%r", text[:80])
    return is_head


#: V081：上游心跳活动原文 → 归一化阶段的**前缀表**（按顺序取第一条命中）。
#: 认不出的活动（包括上游改词）一律退到 `hb.working` —— 卡面**绝不**回显英文原文。
_LD_HB_PROVIDER_PREFIXES = (
    "waiting for provider response",
    "waiting for stream response",
    "waiting for non-streaming api response",
    "receiving stream response",
)
_LD_HB_TOOL_PREFIXES = ("executing tool:", "sequential tool running")
#: 裸工具名（core 的 `current_tool`）形状：单个 ASCII 标识符；sentinel 不算工具。
_LD_HB_TOOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]*$")
_LD_HB_NOT_TOOL = frozenset({"unknown", "none", "n/a", "idle", "ready"})


def _ld_hb_parse(content: str) -> Optional[Tuple[int, int, str]]:
    """拆上游心跳原文 → ``(已运行整分钟, 轮数, 活动原文)``；认不出返回 ``None``。

    上游三种形状（`gateway/run_turn.py::_run_agent_notify_long_running`）都要收：

      * ``⏳ Working — 3 min``                               —— 无活动、无轮数；
      * ``⏳ Working — 3 min — terminal``                    —— 关掉轮数细节时的裸工具名；
      * ``⏳ Working — 9 min — iteration 5, waiting for …``   —— 默认形态。

    V083（v0.7.24）：label/单位是 17 套 locale 的白名单；轮数认简/繁中文与英文，
    其它 locale 的轮数**不解析**（活动原文交给 :func:`_ld_hb_phase` 退 ``hb.working``，
    卡面绝不回显上游原文）。解析失败**不是异常**：调用方退通用短语，原文仍进日志。
    """
    head = _LD_HB_HEAD_RE.match(_ld_hb_text(content))
    if not head:
        return None
    try:
        minutes = int(head.group("mins") or 0)
    except (TypeError, ValueError):      # pragma: no cover - 正则已保证是数字
        minutes = 0
    rest = str(head.group("rest") or "").strip()
    iteration, activity = 0, rest
    if rest:
        iter_match = _LD_HB_ITER_RE.match(rest) or _LD_HB_ITER_ZH_RE.match(rest)
        if iter_match:
            try:
                iteration = int(iter_match.group("n") or 0)
            except (TypeError, ValueError):   # pragma: no cover - 同上
                iteration = 0
            activity = str(iter_match.group("rest") or "").strip()
        elif rest.lower().startswith("iteration"):
            # 形状变了（`/上限` 之外的写法）：只尽力取轮数，活动**整段丢掉**，
            # 绝不把英文字符串当活动回显到卡面。
            found = re.search(r"iteration\s+(\d+)", rest)
            iteration = int(found.group(1)) if found else 0
            activity = ""
    return minutes, iteration, activity


def _ld_hb_phase(activity: str) -> Tuple[str, Dict[str, Any]]:
    """活动原文 → ``(i18n key, 格式化参数)``；认不出退 ``hb.working``（绝不回显原文）。"""
    text = str(activity or "").strip()
    low = text.lower()
    for prefix in _LD_HB_PROVIDER_PREFIXES:
        if low.startswith(prefix):
            return "hb.wait_model", {}
    for prefix in _LD_HB_TOOL_PREFIXES:
        if low.startswith(prefix):
            tail = text.split(":", 1)[1].strip() if ":" in text else ""
            return ("hb.run_tool", {"tool": tail}) if tail else ("hb.working", {})
    if _LD_HB_TOOL_NAME_RE.match(text) and low not in _LD_HB_NOT_TOOL:
        return "hb.run_tool", {"tool": text}
    return "hb.working", {}


def _ld_hb_note(content: str) -> Dict[str, Any]:
    """上游心跳原文 → **双语**面板标题备注节点（V081）。

    只取「阶段 + 轮数」；时长丢掉 —— 页脚有实时耗时，上游那个是整分钟且最长滞后 180s。
    认不出的格式 / 活动退通用短语：卡面**绝不**出现上游英文原文（原文由
    :meth:`_ld_hb_dispatch` 写进日志）。返回 ``{"content": <默认语言>, "i18n_content": …}``，
    :func:`larkdeck.core.cardview.title_with_note` 会**逐语言**合并进面板标题。
    ⚠️ ``i18n_content`` 只有 ``_i18n.DEFAULT_LOCALES``（中/英）两套；专用心跳卡走 markdown
    元素、不承载 ``i18n_content`` ⇒ 那里显示的是 ``content``（固定中文）。
    """
    parsed = _ld_hb_parse(content)
    if parsed is None:
        iteration, activity = 0, ""
    else:
        _minutes, iteration, activity = parsed
    key, fmt = _ld_hb_phase(activity)
    i18n: Dict[str, str] = {}
    for loc in _i18n.DEFAULT_LOCALES:
        phase = _i18n.t(key, loc, **fmt)
        line_key = "hb.line_round" if iteration > 0 else "hb.line_plain"
        i18n[loc] = _i18n.t(line_key, loc, phase=phase, n=iteration)
    default = i18n.get(_i18n.DEFAULT_LOCALES[0]) or next(iter(i18n.values()), "")
    return {"content": default, "i18n_content": i18n}


#: V082：卡级状态词 —— 「回合还活着（工具在跑 / 在等人）」，页脚不许写「已完成」。
#: 与 ``completed`` 共用中性边框色，唯一的区别是页脚那一段文案。
_LD_STATUS_WAITING = "waiting"

#: V084（v0.7.16）：**回合进行中**的三个新状态词。用户 2026-10-07 拍板（A 套文案）：
#: 中间帧的页脚首段原本是空串 ⇒ 与收尾卡只差「少了 ✅」，看起来像已完成。
#: 判据见 :func:`_ld_live_status`（唯一出口），文案见 `core/i18n.py` 的
#: ``panel.status_generating`` / ``panel.status_tool_running`` / ``panel.status_waiting_upstream``。
#: ⚠️ 页脚是 ``markdown`` 元素、不承载 ``i18n_content`` ⇒ 用户可见文案**固定中文**。
#: `stale_after_s` 的默认值（秒）。200 秒 ≈ 上游心跳（180s）的一拍多一点：
#: 正常情况下 `activity_at` 会被 3s 心跳/上游心跳/工具钩子不断刷新，只有
#: **真的没有新活动**（上游卡住、进程被挂起）时才会走到降级。
_STALE_AFTER_S_DEFAULT = 200

#: `stale_after_s` 字符串取值的**唯一合法形状**：ASCII 十进制整数（可带正负号）。
#: ⚠️ 绝不能用 `str.isdigit()` —— 它认全角 `"１"` 与阿拉伯-印度数字 `"١"`，而这些都能被
#: `float()`/`int()` 转成 1 ⇒ 用户写个全角数字就静默变成"1 秒"（审计 A 反例）。
_STALE_INT_RE = re.compile(r"[+-]?[0-9]+")  # 用 fullmatch：match 只认前缀，"1.9" 会被放过

_LD_STATUS_GENERATING = "generating"          # 回合存活、无 running 工具（模型在写）
_LD_STATUS_TOOL_RUNNING = "tool_running"      # 回合存活、有 running 工具
_LD_STATUS_WAITING_UPSTREAM = "waiting_upstream"  # 存活但长时间无任何活动证据（降级）
#: V084：澄清卡在等**人**（不是等工具）—— 与 ``waiting`` 区分：卡上有选项/输入框。
_LD_STATUS_CLARIFY_WAITING = "clarify_waiting"


def _ld_view_status(chat_id: str, *, default: str = "processing") -> str:
    """面板快照的结局词汇（``ok``/``error``/``stopped``）→ **卡级状态词汇**。

    两套词汇的映射只放一处（V4.5，审计 B 的「结构化错误色不可达」）：结构化路径过去在
    finalize 时写死 ``"completed"``，于是**失败回合的收尾卡照样是绿头**、`error`/`stopped`
    这两种状态在结构化车道上根本走不到（只有 `/stop` 的重绘那条路显式传了 stopped）。

    V082 再加一条展示纪律：结局是 ok 但面板里**还有 running 工具** ⇒ 返回
    ``waiting``（不是 completed）—— 上游交互边界的 finalize 与工具的真实状态不可兼得时，
    以「工具还在跑」为准（理由与截图见 :func:`_panel_running_tool`）。
    """
    try:
        snap = _panel.snapshot(chat_id) or {}
        raw = str(snap.get("status") or "")
    except Exception:      # pragma: no cover - 防御性：状态是装饰，绝不许把帧搞失败
        raw = ""
    status = {"ok": "completed", "completed": "completed",
              _panel.STATUS_ERROR: "error", _panel.STATUS_STOPPED: "stopped"}.get(raw, default)
    if status == "completed" and _panel_running_tool(chat_id):
        # V082：面板里还有 running 工具 ⇒ 这个回合**没结束**（上游的交互边界会在回合
        # 中途发 finalize=True，见 `_panel_running_tool`）。此时写「✅ 已完成」与同一张卡
        # 上的 `terminal · Running` 直接打架，用户 2026-10-04 截图反馈过。
        # 只换文案，**不改任何数据**：真正的收尾仍由 post_tool_call / on_session_end 决定。
        return _LD_STATUS_WAITING
    return status


def _ld_status_text(status: Any) -> str:
    """面板结局 → 页脚最前面的状态文案（``✅ 已完成`` / ``❌ 执行出错`` / ``⛔ 已中止``）。

    ⚠️ 这里同时收**两套词汇**（V4.2 实测的静默失败）：面板快照用
    ``ok / error / stopped``，而结构化视图（`_cardview.CardView.header_status`）用
    ``completed / stopped / error``。只认前一套时，`_ld_footer(status="completed")` 会
    **静默少一段** —— 因为传入值非空，连「回落到面板快照」那条路都不会走。
    两套都在这里收口，就是这个映射表唯一的职责。
    """
    key = {
        _panel.STATUS_OK: "panel.status_ok",
        _panel.STATUS_ERROR: "panel.status_error",
        _panel.STATUS_STOPPED: "panel.status_stopped",
        #: 结构化视图的卡级状态词汇（``CardView.header_status``）
        "completed": "panel.status_ok",
        #: V082：回合还没结束（工具在跑 / 在等人）—— 绝不显示成「已完成」
        _LD_STATUS_WAITING: "panel.status_waiting",
        #: V084（v0.7.16）：`processing` 是**中间态**的旧口径（seed 建卡 / 非 native
        #: 预览 / 非收尾 `send()`/`edit_message()` / 判据兜底），过去在这里落成**空串**
        #: ⇒ 页脚首段空白（B 路 3 + A 路 11：用户原抱怨在非 native 车道原样存在）。
        #: 映射到 `✍️ 正在生成`：这些调用点的语义就是「回合在跑、还没终稿」，是**诚实**的。
        "processing": "panel.status_generating",
        #: V084（v0.7.16）：回合进行中的三个新词（中间帧页脚首段不再为空）
        _LD_STATUS_GENERATING: "panel.status_generating",
        _LD_STATUS_TOOL_RUNNING: "panel.status_tool_running",
        _LD_STATUS_WAITING_UPSTREAM: "panel.status_waiting_upstream",
        _LD_STATUS_CLARIFY_WAITING: "panel.status_clarify_waiting",
    }.get(str(status or ""))
    return _i18n.t(key) if key else ""


class LarkDeckMixin:
    """叠在运行时官方 FeishuAdapter 之上的卡片渲染层。

    不继承 ``BasePlatformAdapter`` —— 所有父类实现都来自被叠加的官方适配器类，
    这样既避免 MRO 冲突，也保证「父类有什么我们就有什么」。

    ``__slots__ = ()`` 是刻意的：混入层不持有任何实例状态，状态一律挂在
    ``_ld_*`` 属性上（``_ld_setup()`` 里初始化）。这样这个类可以干净地叠在
    任何官方适配器类之前，不参与任何内存布局假设。
    """

    __slots__ = ()

    #: 末帧也要走 edit_message，而不是另发一条新消息 —— 卡片原地收尾的关键。
    REQUIRES_EDIT_FINALIZE = True

    # ------------------------------------------------------------------ 状态
    def _ld_setup(self) -> None:
        self._ld_state: Dict[str, Dict[str, Any]] = {}
        self._ld_streams: Dict[str, Dict[str, Any]] = {}
        #: v0.7.0 P1：native seed 帧刚失败的短窗口标记（chat -> (turn, monotonic)）。
        #: 核心随后可能在 interim tick 直接 `_first_send(display_text)`，而 display_text
        #: 是 `_compose_frame_content()` 合成文本（可能含 terminal 命令/args）。own 模式
        #: 必须在 `send()` 里识别这个窗口并拒绝把它当正文。
        self._ld_seed_failures: Dict[str, Any] = {}
        #: V075：每个 chat 的专用心跳卡（chat -> (message_id, 创建时刻)）。
        #: 上游心跳 send 永远拿不到 message_id，所以复用只能由插件自己做；有界 + TTL。
        self._ld_hb_cards: Dict[str, Any] = {}
        #: V075：最近一次真实终态/`/stop` 时刻（chat -> monotonic），用于心跳安静窗口：
        #: finalize 之后仍在飞的 180s 心跳不得再补一张中间卡。
        self._ld_recent_final: Dict[str, float] = {}
        #: V084 P2（C5）：**刚收尾**的回合卡（key -> {state, at}）。
        #: 用户抱怨的 M5 场景是「页脚已写 ✅、同一回合又继续干活」—— 收尾时流状态仍按原样
        #: pop 掉（心跳 / `/stop` / 泄漏回收的既有口径**一律不变**），但把那份状态**暂存**
        #: 在这里；同一 key 的后续帧到来时放回 `_ld_streams` ⇒ 帧写在**同一张卡**上、
        #: 页脚按判据重算成进行中词。有界（`_MAX_FINALIZED`）+ TTL（`_STREAM_FINALIZED_TTL_S`）。
        self._ld_finalized: Dict[str, Dict[str, Any]] = {}
        #: V075 P2：最近一次成功 seed 的 `chat:consumer_turn_id`（chat -> (key, at)）。
        #: 只用于区分「同回合 boundary 重开」与「新回合」，绝不与 hook turn_id join。
        self._ld_seed_keys: Dict[str, Any] = {}
        #: V082：刚被**上游交互边界**收尾、但回合其实还没结束的那张卡
        #: （chat -> {message_id, turn, t0, at}）。审批边界之后上游把 native 流降级成
        #: 「got_done 时一次 send()」（`_degrade_native_to_buffered_send`），那一条终稿
        #: 必须**落回同一张卡**，否则用户看到两张卡、面板在同一批工具上各画一遍
        #: （2026-10-04 真机截图）。有界 + TTL，换回合即失效。
        self._ld_boundary_cards: Dict[str, Any] = {}
        self._ld_lock = threading.Lock()

    def _ld_track(self, message_id: str, chat_id: str,
                  *, turn_card: bool = True) -> None:
        if not message_id:
            return
        with self._ld_lock:
            if len(self._ld_state) >= _MAX_TRACKED:
                # 按「最近活动」淘汰，**不按创建时刻**：长回合的卡创建得早但仍在被编辑，
                # 按 t0 淘汰会把它们踢出去 —— 之后 edit_message 找不到追踪项就回落内置
                # 实现，而内置走 message.update、对 interactive 卡会被飞书拒，卡片永久冻结。
                oldest = sorted(self._ld_state.items(),
                                key=lambda kv: kv[1].get("last", kv[1].get("t0", 0.0)))
                for key, _ in oldest[: _MAX_TRACKED // 2]:
                    self._ld_state.pop(key, None)
            now = time.monotonic()
            # last_text 只用于「中止时原地重绘」，见 _ld_redraw_stopped。
            # 单个 chat 只留最近一张**回合卡**的正文（旧的清掉），所以内存量级 =
            # 回合卡数 × 该卡正文；非回合卡（系统提示/心跳）不参与这条「只留最近一张」的
            # 竞争 —— 否则一条系统提示就会把真实回合卡的回落正文清掉，`/stop` 找不到候选
            # （A 路审计 2026-09-23 实测 turn→notice→stop 复现）。
            if turn_card:
                for other in self._ld_state.values():
                    if other.get("chat_id") == chat_id:
                        other["last_text"] = ""  # 只留最近一张回合卡的正文
            self._ld_state[message_id] = {"chat_id": chat_id, "t0": now, "last": now,
                                          "last_text": "",
                                          "turn_card": bool(turn_card)}

    def _ld_note_text(self, message_id: str, text: str) -> None:
        """记下这张卡最后渲染过的正文（供非 native 路径的「中止重绘」用）。

        上限按 **JSON 转义后的字节数**（:func:`_card_body_bytes`），与「这张卡装不装得下
        状态小面板」的守卫**同口径**：**发得出去的卡就存得下正文、也一定画得上色**。
        真正超限时**不静默**：留一条限流日志说明「中止时这张卡不会变色」——
        静默降级是本项目的头号失败模式（审计实测出来的）。
        """
        body = str(text or "")
        size = _card_body_bytes(body)
        # 判据只有**一个**：留下它之后，`/stop` 那张卡能不能既发得出去、又画上色。
        # ⚠️ `_MAX_TRACKED_TEXT` **不能**当充分条件（第十路审计实测）：纯 CJK 在
        # JSON 126890 字节就已经画不上色 —— 比阈值 126976 **低 86 字节**，于是那 86 字节的
        # 带里会「留下了正文、却发出一次没有颜色的 patch」。所以这里只在**明显没戏**时
        # 用阈值省掉一次构造，其余一律问真判据（:func:`_stop_redraw_would_paint`）。
        entry = self._ld_state.get(message_id) if isinstance(self._ld_state, dict) else None
        chat = str((entry or {}).get("chat_id") or "")
        panel = None
        footer = None
        if chat:
            try:
                panel = self._ld_panel(chat, report_empty=True)
                footer = self._ld_frame_footer({
                    "message_id": message_id, "chat_id": chat,
                    "t0": (entry or {}).get("t0"), "status": _panel.STATUS_STOPPED,
                })
            except Exception:                 # pragma: no cover - 判据是装饰，绝不因此丢正文
                panel = None
                footer = None
        structured_card: Optional[Dict[str, Any]] = None
        if _ld_visual_engine() == "structured":
            try:
                _view = self._ld_cardview(chat, body, status="stopped",
                                          started=(entry or {}).get("t0"),
                                          message_id=message_id)
                if footer:
                    _view.footer = footer
                structured_card = self._ld_fit_structured_card(_view)
            except Exception:                 # pragma: no cover - 判据是装饰，绝不因此丢正文
                structured_card = None
        if size > _HOPELESS_BYTES or not _stop_redraw_would_paint(
                body, panel=panel, footer=footer,
                structured_card=structured_card):
            _log_note_text_skipped(size, len(body.encode("utf-8", "ignore")))
            body = ""
        with self._ld_lock:
            entry = self._ld_state.get(message_id)
            if isinstance(entry, dict):
                entry["last_text"] = body
            if body:
                # 内存上界：最多 _MAX_TEXT_ENTRIES 份正文，超出清掉最久没用过的
                holders = sorted((mid for mid, value in self._ld_state.items()
                                  if value.get("last_text")),
                                 key=lambda mid: self._ld_state[mid].get("last", 0.0))
                for stale_id in holders[:-_MAX_TEXT_ENTRIES]:
                    self._ld_state[stale_id]["last_text"] = ""

    def _ld_drop_message(self, message_id: str, code: int) -> None:
        """把一条**已经不存在**的消息标死：清追踪 + 清回合状态 + 限流留痕（R5 的撤回守卫）。

        ⚠️ 只清我们自己那一份状态：**不补发、不另建卡**。补发是核心的事（fail-open 链），
        我们补发就会变成「DM 两张卡」——那是本项目明确要避免的形态。
        """
        if not message_id:
            return
        _log_withdrawn_once(int(code))
        try:
            self._ld_forget(message_id)
        except Exception:      # noqa: BLE001 —— 守卫本身绝不许把帧路径炸掉
            logger.debug("[larkdeck] 清追踪失败（忽略）", exc_info=True)

    def _ld_known(self, message_id: str) -> Optional[Dict[str, Any]]:
        """查这张卡是不是我们自己发的（并顺带刷新「最近活动」，供淘汰用）。

        刻意写成**永不抛**：``edit_message`` 的第一行就会调它，而那一行在 try 之外 ——
        一旦 ``_ld_setup()`` 没跑成（构造期异常被上层吞掉），``AttributeError`` 会直接
        穿进核心的每帧编辑路径，破坏「卡片失败必须回落官方实现」这条不变量。
        宁可返回 None（调用方据此回落 ``super()``），也不能抛。
        """
        state = getattr(self, "_ld_state", None)
        lock = getattr(self, "_ld_lock", None)
        if not isinstance(state, dict) or lock is None:
            return None
        try:
            with lock:
                entry = state.get(message_id)
                if not entry:
                    return None
                # 刷新最近活动：淘汰必须按「最近用过」而不是「创建时刻」，
                # 否则长回合的卡会被踢掉，之后编辑回落内置实现、卡片永久冻结。
                entry["last"] = time.monotonic()
                return dict(entry)
        except Exception:  # pragma: no cover - 防御性
            logger.debug("[larkdeck] 查卡片追踪失败", exc_info=True)
            return None

    def _ld_stream_for_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        """按 message_id 找当前活跃的 native stream state（浅拷贝；找不到 None）。"""
        if not message_id:
            return None
        lock = getattr(self, "_ld_lock", None)
        streams = getattr(self, "_ld_streams", None)
        if lock is None or not isinstance(streams, dict):
            return None
        with lock:
            for state in streams.values():
                if isinstance(state, dict) and str(state.get("message_id") or "") == message_id:
                    return dict(state)
        return None

    def _ld_note_seed_failure(self, chat_id: str, turn_id: str) -> None:
        chat = str(chat_id or "").strip()
        if not chat:
            return
        with self._ld_lock:
            self._ld_seed_failures[chat] = (str(turn_id or ""), time.monotonic())

    def _ld_seed_failure_active(self, chat_id: str, ttl: float = 15.0) -> bool:
        chat = str(chat_id or "").strip()
        if not chat:
            return False
        now = time.monotonic()
        with self._ld_lock:
            item = self._ld_seed_failures.get(chat)
            if not item:
                return False
            if now - float(item[1]) > ttl:
                self._ld_seed_failures.pop(chat, None)
                return False
            return True

    def _ld_clear_seed_failure(self, chat_id: str) -> None:
        chat = str(chat_id or "").strip()
        if not chat:
            return
        with self._ld_lock:
            self._ld_seed_failures.pop(chat, None)

    def _ld_stream_key_for_message(self, message_id: str) -> Optional[str]:
        """按 message_id 找活跃 native stream 的 key（找不到 None）。"""
        if not message_id:
            return None
        lock = getattr(self, "_ld_lock", None)
        streams = getattr(self, "_ld_streams", None)
        if lock is None or not isinstance(streams, dict):
            return None
        with lock:
            for key, state in streams.items():
                if isinstance(state, dict) and str(state.get("message_id") or "") == message_id:
                    return str(key)
        return None

    def _ld_stream_own_text(self, chat_id: str, stream_state: Dict[str, Any]) -> str:
        """own 模式取该流对应的正文；绑定/回合漂移时返回空（fail-open，不串会话/回合）。"""
        chat = str(chat_id or "").strip()
        stored = str(stream_state.get("session_id") or "")
        bound = str(_panel.bound_session_id(chat) or "") if chat else ""
        if stored and bound and stored != bound:
            _log_body_diag_once(
                "own-binding-drift",
                "[larkdeck] 卡片会话绑定漂移：stream_session=%s bound_session=%s"
                "（按空正文 fail-open，不串会话）", stored[:16], bound[:16])
            return ""
        stored_gen = int(stream_state.get("answer_gen") or 0)
        try:
            bucket_gen = (_panel.answer_generation(chat, require_binding=True)
                          if chat else 0)
        except Exception:  # pragma: no cover - 防御性
            bucket_gen = 0
        if stored_gen != bucket_gen:
            _log_body_diag_once(
                "own-generation-drift",
                "[larkdeck] 卡片正文世代漂移：stream_gen=%s bucket_gen=%s"
                "（按空正文 fail-open，不串会话/回合）", stored_gen, bucket_gen)
            return ""
        return self._ld_own_text(chat)

    def _ld_forget(self, message_id: str) -> None:
        with self._ld_lock:
            self._ld_state.pop(message_id, None)
            # native 回合状态也一并清掉：finalize 失败后核心回落 edit_message 成功时，
            # 单靠 edit_message 的 _ld_forget 会漏掉 _ld_streams 里的回合残留。
            stale = [key for key, state in self._ld_streams.items()
                     if state.get("message_id") == message_id]
            for key in stale:
                self._ld_streams.pop(key, None)

    @staticmethod
    def _ld_context_segment(snap: Optional[Dict[str, Any]] = None) -> str:
        """页脚里的上下文用量片段；样式由 ``context_style`` 决定（text / bar / both）。"""
        snap = snap if snap is not None else _context.snapshot()
        style = str(_cfg_raw("context_style") or "text").strip().lower()
        if style not in ("text", "bar", "both"):
            style = "text"
        return _cards.context_indicator(
            snap.get("input_tokens"), snap.get("context_max"), style=style,
        )

    @classmethod
    def _ld_frame_footer(self, state: Dict[str, Any], *,
                         turn_card: bool = True,
                         default_status: str = "") -> Optional[str]:
        """**帧路径**的页脚 = 基数页脚（v0.7.2 起不再接短码）。

        两条纪律：
        ① **没有基数页脚就返回 `None`** —— 「页脚=无」是排查「钩子没喂数据」的诊断信号
           （自检行里也有它），不许被任何附加内容抹掉；
        ② 短码（`message_id`/`card_id` 后 6 位）**只进日志自检行**（`卡片=xxxxxx`），
           用户可见处一律不出现（用户 2026-09-21 口径；`test_v4_17b` 扫整卡与出站载荷）。
        """
        if not turn_card:
            return None
        # Design D：状态在**这里**显式解析（state 优先，其次本回合 panel 快照），
        # 再交给纯格式器 `_ld_footer` —— 非回合早已 return None。
        # `default_status` 只给**没有显式 status 的收尾调用点**兜底（DEGRADE 帧）；
        # `send()` / `edit_message()` 都在本帧解析好 status 显式传入，不靠它猜。
        chat_id = str(state.get("chat_id") or "")
        raw = state.get("status")
        if not raw and chat_id:
            try:
                snap = _panel.snapshot(chat_id)
            except Exception:
                snap = None
            raw = snap.get("status") if isinstance(snap, dict) else None
        norm = str(raw or "")
        # V084：白名单必须与 `_ld_status_text` 的词表同步 —— 只放行结局词时，新词会被
        # 当成"未知"替换成 `default_status`（通常空串），页脚又变回空白（C 路审计点名）。
        if norm in ("ok", "completed", "error", "stopped", _LD_STATUS_WAITING,
                    _LD_STATUS_GENERATING, _LD_STATUS_TOOL_RUNNING,
                    _LD_STATUS_WAITING_UPSTREAM, _LD_STATUS_CLARIFY_WAITING):
            status = norm                      # 两套词汇都收（`_ld_status_text` 认）
        else:
            status = default_status            # processing/缺失 ⇒ 收尾 default，绝不脑补
        return self._ld_footer(chat_id=chat_id,
                               started=state.get("t0"),
                               status=status or None,
                               turn_card=True)

    @staticmethod
    def _ld_note_activity(chat_id: str) -> None:
        """V084（v0.7.16）C9：刷新「进展证据」时间戳（`panel.activity_at`）。

        adapter 侧只有两个调用点：① 流式帧入口、③ 上游心跳。begin_turn / 工具钩子 /
        推理增量 / `post_api_request` 在 panel 侧经 ``panel._touch_locked`` 自己刷。
        失败一律吞掉 —— 状态是装饰，绝不许把渲染搞失败（与 `_ld_view_status` 同纪律）。
        """
        try:
            _panel.note_activity(str(chat_id or ""))
        except Exception:      # pragma: no cover - 防御性
            pass

    @staticmethod
    def _ld_activity_age(chat_id: str) -> Optional[float]:
        """V084 P2：距上次「进展证据」的秒数；**没有记录返回 ``None``**。

        与 :meth:`_ld_note_activity` 同一套纪律：只读、绝不刷新（读路径刷新会让
        降级永不触发 —— 这正是 `alive_at` 不可用的原因），失败一律吞掉。
        """
        try:
            return _panel.activity_age(str(chat_id or ""))
        except Exception:      # pragma: no cover - 防御性
            return None

    def _ld_turn_alive(self, *, key: str = "", message_id: str = "") -> bool:
        """V084：**正向**存活判据 —— 该卡对应的回合状态还在 `self._ld_streams` 里。

        ⚠️ 不许用「没收到 `on_session_end`」当存活依据（A/B 路实测证伪）：钩子未注册、
        迟到、或网关进程重启都会让一张**早已结束**的卡看起来还活着。

        两条查法（A 路 9 / B 路 5 / C 路低：早先 `message_id` 是**死参**）：
          * `key` 非空 ⇒ 直接查（native 用 `chat:turn_id` 键）；**并且**若两边都带
            message_id，必须一致 —— 同 key 换卡（DEGRADE/切卡）后旧 mid 不许再算存活。
          * `key` 为空但 `message_id` 非空 ⇒ 按 mid 反查（`_ld_stream_key_for_message`）：
            这条给 `edit_message` 车道用（它只拿得到 mid）。
        两者都没有 ⇒ False（非 native 降级 `send()` 没有 stream 状态，由调用方按
        "非收尾整卡 = 中间态"另行判断）。
        """
        try:
            mid = str(message_id or "")
            if key:
                with self._ld_lock:
                    state = self._ld_streams.get(key)
                if not isinstance(state, dict):
                    return False
                own = str(state.get("message_id") or "")
                # 两边都有 mid 才比对（有一边为空说明这条流还没拿到卡片 id，不能据此否定）
                return not (mid and own and own != mid)
            if mid:
                return self._ld_stream_key_for_message(mid) is not None
            return False
        except Exception:      # pragma: no cover - 状态是装饰，绝不许把渲染搞失败
            return False

    def _ld_live_status(self, *, chat_id: str = "", key: str = "",
                        message_id: str = "", segment_final: bool = False) -> str:
        """页脚首段判据的**唯一入口**：算完状态后补一条可机械核对的观测留痕（C8）。

        留痕只在**有 key**（真回合）时写，且按"**状态变化必记 + 同 `(key, status)` 60 秒
        限流**"节流 —— 心跳每 3s 一拍，不节流会把日志冲垮；而状态**变化**必须立刻留痕，
        否则真机排障时最关键的"它什么时候开始撒谎"这一条会丢。
        """
        status = self._ld_live_status_impl(chat_id=chat_id, key=key,
                                           message_id=message_id,
                                           segment_final=segment_final)
        if key:
            try:
                self._ld_note_status_decision(
                    key=key, message_id=message_id, segment_final=segment_final,
                    status=status)
            except Exception:      # pragma: no cover - 观测是装饰，绝不许影响判据
                logger.debug("[larkdeck] 状态决策留痕失败", exc_info=True)
        return status

    def _ld_note_status_decision(self, *, key: str, message_id: str = "",
                                 segment_final: bool = False,
                                 status: str = "") -> None:
        """C8：卡面状态决策行（固定 `key=value` 字段，便于 grep / 机械核对）。

        字段口径（P3 计划写死，改字段名等于改验收口径）：
        ``key`` 流 key · ``mid`` 卡片 message_id · ``seq`` 当前 ck_seq ·
        ``segment_final`` 是否收尾帧 · ``turn_alive`` 回合是否存活 ·
        ``running_tool`` / ``running_clarify`` 面板快照里的 running 项 ·
        ``panel_status`` 面板原始 status · ``age`` 活动年龄（秒） ·
        ``stale_after`` 降级阈值（秒） · ``status`` 判据结论 ·
        ``footer`` 页脚首段文案（就是 status 的对外文案） · ``reason`` 命中的规则。
        """
        state = self._ld_stream_get(key) or {}
        chat = key.partition(":")[0]
        try:
            snap = _panel.snapshot(chat) or {}
        except Exception:          # pragma: no cover - 防御性
            snap = {}
        age = self._ld_activity_age(chat)
        threshold = _stale_after_s()
        reason = {
            "error": "terminal_error", "stopped": "terminal_stopped",
            "completed": "segment_final",
            _LD_STATUS_CLARIFY_WAITING: "waiting_human",
            _LD_STATUS_WAITING: "segment_final_running_tool",
            _LD_STATUS_TOOL_RUNNING: "alive_running_tool",
            _LD_STATUS_WAITING_UPSTREAM: "stale_no_activity",
            _LD_STATUS_GENERATING: "alive_generating",
        }.get(status, "no_signal")
        fields = {
            "key": key, "mid": str(state.get("message_id") or message_id or ""),
            "seq": _ck_seq(state),
            "segment_final": int(bool(segment_final)),
            "turn_alive": int(bool(self._ld_turn_alive(key=key, message_id=message_id))),
            "running_tool": int(bool(_panel_running_tool(chat))),
            "running_clarify": int(bool(_panel_has_running_clarify(chat))),
            "panel_status": str(snap.get("status") or ""),
            "age": "" if age is None else f"{float(age):.1f}",
            "stale_after": threshold,
            "status": status or "-",
            "footer": _ld_status_text(status) or "-",
            "reason": reason,
        }
        if not _ld_status_should_log(key, status):
            return
        logger.info("[larkdeck] 状态决策 " + " ".join(
            f"{name}={_ld_log_value(value)}" for name, value in fields.items()))

    def _ld_live_status_impl(self, *, chat_id: str = "", key: str = "",
                             message_id: str = "", segment_final: bool = False) -> str:
        """V084（v0.7.16）：**页脚首段（卡面状态词）的唯一判据**。

        判据顺序与理由见 `docs/internal/plans/plan-v0.7.16-status.md` §1（P0 三路审计收敛版）：

        0) `error`/`stopped` 最先判 —— 否则失败回合会被第 1 条的乐观 ✅ 抢走（C 路）；
           条件 = `segment_final or not alive` **或"面板记的是本回合"**（审计 A 第二遍的
           F1 撒谎窗口：回合失败但流还活着、这一帧又不是收尾帧时，旧条件会把失败回合写成
           `✍️ 正在生成` —— 心跳 tick 就是这条路径，且没有任何后续重绘纠正它）。
           "本回合"= 面板快照的 `turn_id` 与流 key 的 turn 段**完全相等**；任一侧取不到
           就**退回旧条件**（宁可少说一句结局词，也不把上一回合的 error 扣到本回合头上）。
        1) `segment_final` ⇒ 乐观终态 ✅：**不许**再要求 `not alive`（正常 finalize 渲染时
           流往往还没 pop，加了会把最常见的正常收尾写成"正在生成" —— A/B/C 三路同一处阻断）；
        2) 澄清卡在等**人** ⇒ `⏸ 等待你的选择`；
        3) 收尾型渲染 + running 工具 ⇒ `⏸ 等待中`（V082 语义，不回退）；
        4) 存活 + running 工具 ⇒ `⚙️ 正在执行工具`；
        5) 存活 + 无 running 工具 ⇒ `✍️ 正在生成`；
        6) 无正向信号 ⇒ `""`（**不说假话**：宁可少说一句）。

        降级（`⏳ 等待响应`）在 P2 接入 `stale_after_s`，只作用于第 5 条，且只认
        `activity_at`（独立字段，显式入口刷新，读路径绝不刷新）。
        """
        try:
            snap = _panel.snapshot(chat_id) or {}
            raw = str(snap.get("status") or "")
        except Exception:      # pragma: no cover - 防御性：状态是装饰
            raw = ""
        alive = self._ld_turn_alive(key=key, message_id=message_id)
        running_tool = False
        running_clarify = False
        if chat_id:
            try:
                running_tool = bool(_panel_running_tool(chat_id))
                running_clarify = bool(_panel_has_running_clarify(chat_id))
            except Exception:  # pragma: no cover - 防御性
                running_tool = running_clarify = False
        # 0) 结局词最先判（error/stopped 不许被乐观 ✅ 覆盖）。
        #    ⚠️ 审计 A 第二遍 F1：光看 `segment_final or not alive` 会留一个**撒谎窗口** ——
        #    回合已经 error、但流还活着且这一帧不是收尾帧（心跳 tick 正是这条路径）⇒ 判据
        #    落到第 4/5 条，把失败回合写成「正在生成」，而且**没有后续重绘纠正**。
        #    所以补一条**回合身份比对**：面板快照记的 turn 就是本回合 ⇒ 结局词立刻赢。
        #    两侧任一取不到 turn 就不算同一回合 ⇒ 退回旧条件（fail-closed：绝不把上一回合
        #    的结局扣到本回合头上）。
        same_turn = bool(_panel_turn_of(snap)) and _panel_turn_of(snap) == _turn_of_key(key)
        if raw == _panel.STATUS_ERROR and (segment_final or not alive or same_turn):
            return "error"
        if raw == _panel.STATUS_STOPPED and (segment_final or not alive or same_turn):
            return "stopped"
        # 1) 流段收尾 ⇒ 乐观终态（正常收尾就走这里，不依赖 on_session_end 的排队时序）
        if segment_final and not running_tool and not running_clarify:
            return "completed"
        # 2) 等人类（澄清/选项）—— 与"等工具"区分
        if running_clarify:
            return _LD_STATUS_CLARIFY_WAITING
        # 3) 收尾型渲染 + 工具还在跑 ⇒ 保守说"等待"（V082）
        if segment_final and running_tool:
            return _LD_STATUS_WAITING
        # 4/5) 回合存活 ⇒ 显式"进行中"
        if alive:
            if running_tool:
                return _LD_STATUS_TOOL_RUNNING
            # 5) 存活 + 无 running 工具：默认「正在生成」；**只有这一条**允许按
            #    `stale_after_s` 降级成「等待响应」（P2 C6）。三条边界：
            #      * 阈值 <= 0 ⇒ 关闭降级；
            #      * `activity_age` 未知（面板里没有活动记录）⇒ **绝不降级** ——
            #        宁可少说一句，也不能把刚起步的回合说成"在等上游"；
            #      * 恰好等于阈值 ⇒ **不降级**（严格大于才算陈旧）。
            threshold = _stale_after_s()
            if threshold > 0:
                age = self._ld_activity_age(chat_id)
                if age is not None and age > threshold:
                    return _LD_STATUS_WAITING_UPSTREAM
            return _LD_STATUS_GENERATING
        # 6) 无正向信号：不猜、不说假话
        return ""

    @classmethod
    def _ld_footer(cls, chat_id: str = "", started: Optional[float] = None,
                   status: Optional[str] = None, *,
                   turn_card: bool = False) -> Optional[str]:
        """页脚一行：``状态 · 时长 · 模型 · ctx 用量``（v0.7.2 起**没有短码**、
        **也没有段前缀 emoji** —— B1，2026-09-22）。

        用户 2026-09-17 明确指定（对齐 aiduPOP 的页脚观感）：
          * 状态放**最前面**（``✅ 已完成`` / ``❌ 执行出错`` / ``⛔ 已中止``）；
          * 模型名从面板标题搬到页脚；
          * 上下文用量留在页脚；**卡短码不在这里**（用户 2026-09-21 口径：页脚不要它）。
        面板标题因此只保留 ``轮数 · 工具数``。

        **R7 扩展**（配置 ``footer_metrics``，默认 ``off``）：
          * ``basic`` —— 加缓存命中率（``cache 75%``）与本回合 API 次数（``api 7``）；
          * ``full``  —— 再加首字节延迟（``ttfb 0.4s``）。
        数据来自官方钩子（见 :mod:`larkdeck.core.context`）：钩子还没触发时该段自然缺失，
        全缺就返回 ``None``（不渲染脚注元素）。**任何情况下不抛异常** —— 页脚是装饰，
        不能因为它把整张卡片搞坏。
        """
        try:
            # Design D（v0.7.3）：非回合消息**整段不渲染页脚**；默认 False 是
            # fail-closed —— 不确定就静默，绝不抄 panel 快照里的上一个回合状态。
            if not turn_card:
                return None
            if not _cfg("footer"):
                return None
            mode = str(_cfg_raw("footer_metrics") or "off").strip().lower()
            if mode not in ("off", "basic", "full"):
                mode = "off"          # 认不出的值按 off（不猜、不放大）
            ctx_snap = _context.snapshot() or {}
            # 纯格式器：**不读 panel 快照**（Design D）。回合状态由调用方显式传入；
            # 缺失就只出耗时/模型/ctx，绝不自己发明「已完成」。
            status_text = _ld_status_text(status)
            model = ""
            same_session = True
            if _cfg("show_model"):
                # 模型优先取**本回合**的（`on_stream_start` 载荷 ⇒ panel 会话桶）。
                # 只有拿不到时，才退回 `context` 的进程级快照 —— 而且必须**同一个会话**，
                # 否则显示的是别的会话（定时任务 / 后台 review）的模型（用户 2026-10-10 截图）。
                panel_model = ""
                panel_provider = ""
                bound = ""
                try:
                    panel_model, panel_provider = _panel.turn_model(chat_id)
                    bound = _panel.bound_session_id(chat_id)
                except Exception:      # pragma: no cover - 装饰性数据，绝不因它失败
                    panel_model = ""
                if panel_model:
                    try:
                        model = str(_context.display_model(panel_model,
                                                           provider=panel_provider) or panel_model)
                    except Exception:      # pragma: no cover - 防御性
                        model = panel_model
                else:
                    ctx_sid = str(ctx_snap.get("session_id") or "")
                    if bound and ctx_sid and ctx_sid != bound:
                        # 快照属于**另一个会话** ⇒ 模型与 ctx 用量都是别人的，整段不用。
                        same_session = False
                        ctx_snap = {}
                    else:
                        model = str(ctx_snap.get("model_display") or "")
            duration = None
            # ⚠️ truthy 判据：``started=0`` 不是合法回合起点（monotonic 不会为 0），
            # 当「有起点」会算出机器 uptime 级别的假耗时（2026-09-17 审计 M6）。
            if started:
                try:
                    duration = max(0.0, time.monotonic() - float(started))
                except (TypeError, ValueError, OverflowError):
                    duration = None
            metric_snap = ctx_snap if (mode != "off" and same_session) else {}
            return _cards.footer_line(
                status=status_text,
                duration=duration,
                model=model,
                context=cls._ld_context_segment(ctx_snap),
                cache=metric_snap.get("cache_pct") if mode in ("basic", "full") else None,
                api=metric_snap.get("api_call_count") if mode in ("basic", "full") else None,
                ttfb=(None if metric_snap.get("ttfb_ms") is None
                      else float(metric_snap["ttfb_ms"]) / 1000.0)
                if mode == "full" else None,
                theme=_ld_theme(),
            )
        except Exception:
            logger.debug("[larkdeck] 页脚渲染失败，跳过", exc_info=True)
            return None

    @classmethod
    def _ld_panel_summary(cls, snap: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """外层折叠面板标题：``💭 思考 1.6s · 🛠️ 工具执行 · 3 步``（i18n 节点）。

        用户 2026-09-17 指定向 CLS 看齐：思考与工具用**两个不同的 emoji**，思考显示
        耗时、工具显示步数。返回的是 ``i18n_text`` 节点（不是裸字符串），折叠面板标题
        在中英文客户端各显示各的；``cards.unified_panel`` 直接把它当 plain_text 用。
        缺数据就少一段；全缺返回 ``None``，调用方退回固定标题「执行详情」。
        """
        try:
            rounds = [item for item in (snap.get("rounds") or []) if isinstance(item, dict)]
            tools = snap.get("tools") or []
            reasoning = str(snap.get("reasoning") or "")
            count = len(tools)
            elapsed_ms = _cards._rounds_elapsed_ms(rounds)
            if count:
                if rounds or reasoning:
                    if elapsed_ms > 0:
                        key = ("panel.summary_both_one" if count == 1
                               else "panel.summary_both")
                        return _i18n.i18n_text(
                            key, elapsed=_cards.format_elapsed(elapsed_ms / 1000.0), n=count)
                    key = ("panel.summary_both_plain_one" if count == 1
                           else "panel.summary_both_plain")
                    return _i18n.i18n_text(key, n=count)
                key = "panel.sec_tools_one" if count == 1 else "panel.sec_tools"
                return _i18n.i18n_text(key, n=count)
            if rounds or reasoning:
                if elapsed_ms > 0:
                    return _i18n.i18n_text(
                        "panel.sec_thinking",
                        elapsed=_cards.format_elapsed(elapsed_ms / 1000.0))
                return _i18n.i18n_text("panel.sec_thinking_plain")
            return None
        except Exception:
            logger.debug("[larkdeck] 面板标题渲染失败，跳过", exc_info=True)
            return None

    @classmethod
    def _ld_panel_parts(cls, chat_id: str = "", *,
                        report_empty: bool = False) -> Tuple[str, str]:
        """面板的**两块**内容（CardKit 实体卡用，R3 收窄版）：``(推理块, 工具块)``。

        为什么拆两块：推理文本**逐字在长**（轮次标题的耗时每秒还在变）⇒ 装推理的那个元素
        几乎每帧都要重写；而工具行**只在工具开始/结束时才变**。合成一个 markdown 时，
        那几十行工具摘要会跟着推理一起每帧重发（实测 ≈2.7KB/帧）。两块走**同一次**
        `card.batch_update` ⇒ **逻辑写次数一次都不增加**；去重（`ck_decor`）让工具块
        只在工具事件那一帧才发。

        与 :meth:`_ld_panel_markdown` **同源快照、同一套上限**，所以拆开不会改变用户看到的内容：
        `cards.panel_markdown()`（普通卡 / `patch` 传输）就是这两块的拼接（先推理、后工具）。

        任何异常都退回空串（面板是装饰，绝不因为它把帧搞失败）。
        """
        show_reasoning = _ld_show_reasoning()   # §9.3：这条车道同样要过 show_reasoning 过滤
        try:
            if not _cfg("unified_panel"):
                # 与 `_ld_panel_markdown` 同一条门禁（关掉面板的人不该在 cardkit 下还看到面板）
                return "", ""
            snap = _panel.snapshot(chat_id) or {}
            steps = [
                _cards.tool_step(
                    str(t.get("name") or "tool"),
                    status=str(t.get("status") or "ok"),
                    duration_ms=t.get("duration_ms"),
                    preview=str(t.get("preview") or ""),
                    theme=_ld_theme(),
                )
                for t in (snap.get("tools") or [])
            ]
            _body, _tools_text = (
                _cards.panel_rounds_markdown(
                    # show_reasoning=false ⇒ 只留 `💭 思考 · 1.6s` 摘要行，正文一个字不上卡
                    reasoning=str(snap.get("reasoning") or ""),
                    rounds=snap.get("rounds") or [],
                    include_text=show_reasoning,
                    max_reasoning_chars=_cfg_int("max_reasoning_chars", _cards.MAX_REASONING_CHARS),
                ),
                _cards.panel_tools_markdown(
                    tools=steps,
                    max_tool_chars=_cfg_int("max_tool_result_chars", _cards.MAX_TOOL_RESULT_CHARS),
                    max_steps=_cfg_int("max_panel_steps", _cards.MAX_PANEL_STEPS),
                ),
            )
            if not (_body or _tools_text) and report_empty:
                # ⚠️ **只在收尾帧报**（R11 §3.4 的真机噪声收口）：`report_empty` 由
                # 「这一帧是不是终局帧」决定，默认 False —— 因为**建卡 seed 帧必然为空**
                # （那一刻还没有任何过程数据），旧写法会在每个回合开头都打一条
                # 「面板为空 · 诊断」，把真正的异常淹掉。判据见 `_log_empty_panel_once`。
                _log_empty_panel_once(chat_id)
            return _body, _tools_text
        except Exception:
            logger.debug("[larkdeck] 面板两块渲染失败，跳过", exc_info=True)
            return "", ""

    @classmethod
    def _ld_panel_markdown(cls, chat_id: str = "") -> str:
        """面板内容的 **markdown 文本**（**普通卡 / `patch` 传输**用，见 :func:`cards.panel_markdown`）。

        与 :meth:`_ld_panel` 取**同一份快照、同一套上限**，所以两条传输看到的内容一致；
        差别只是载体（多个元素 vs 一个 markdown 字符串）。任何异常都退回空串（面板是装饰）。

        ⚠️ **CardKit 实体卡不再用它**（R3 收窄版起改用 :meth:`_ld_panel_parts` 的两块）。
        ⚠️⚠️ 与 `cards.panel_markdown` 一样，**它现在在生产里也没有调用方了**：
        `/stop` 重绘、降级车道、收尾整卡替换与普通卡走的是 `_ld_panel()` → `unified_panel`
        （另一条渲染路径）。保留它是给**单测与 `probe_render.py`** 用的对拍基准，
        别再把它描述成「几条车道共用」。
        """
        show_reasoning = _ld_show_reasoning()   # §9.3：这条车道同样要过 show_reasoning 过滤
        try:
            if not _cfg("unified_panel"):
                return ""          # 与 `_ld_panel` 同一条门禁（关掉面板的人不该在 cardkit 下还看到面板）
            snap = _panel.snapshot(chat_id) or {}
            steps = [
                _cards.tool_step(
                    str(t.get("name") or "tool"),
                    status=str(t.get("status") or "ok"),
                    duration_ms=t.get("duration_ms"),
                    preview=str(t.get("preview") or ""),
                    theme=_ld_theme(),
                )
                for t in (snap.get("tools") or [])
            ]
            if not steps and not snap.get("rounds") and not snap.get("reasoning"):
                return ""
            return _cards.panel_markdown(
                reasoning=str(snap.get("reasoning") or ""),
                rounds=snap.get("rounds") or [],
                include_reasoning_text=show_reasoning,
                tools=steps,
                max_reasoning_chars=_cfg_int("max_reasoning_chars", _cards.MAX_REASONING_CHARS),
                max_tool_chars=_cfg_int("max_tool_result_chars", _cards.MAX_TOOL_RESULT_CHARS),
                max_steps=_cfg_int("max_panel_steps", _cards.MAX_PANEL_STEPS),
            )
        except Exception:
            logger.debug("[larkdeck] 面板 markdown 渲染失败，跳过", exc_info=True)
            return ""

    @classmethod
    def _ld_panel(cls, chat_id: str = "", *,
                  report_empty: bool = False) -> Optional[Dict[str, Any]]:
        """底部折叠面板：推理过程 + 工具步骤 + 状态色（数据来自 :mod:`larkdeck.core.panel`）。

        ``chat_id`` 决定面板归属：由 ``pre_gateway_dispatch`` 观察到的
        ``chat_id -> session_id`` 映射给出**确定性**归属，并发会话不再串台。
        拿不到映射时（新会话首回合 / 老版本 Hermes）自动退回「最近活跃会话」的旧行为
        —— **归属失败绝不能导致面板不渲染**。

        ⚠️ **不再收 ``started``**（2026-09-17）：面板标题只放 CLS 观感的
        「💭 思考 / 🛠️ 工具执行」摘要，模型名与回合耗时都在页脚（``_ld_footer``）。
        删掉形参是为了让「面板标题不会再有耗时」由**签名**保证，而不是靠调用方记得别传。

        没有数据（钩子未触发 / reasoning 未开启 / 面板关掉）就返回 ``None``，
        ``reply_card`` 会自然跳过这个元素。与页脚同理：**任何情况下不抛异常**，
        面板是装饰，不能因为它把整张卡片搞坏。
        """
        show_reasoning = _ld_show_reasoning()   # §9.3：DEGRADE/旧车道同样要过这条过滤
        try:
            if not _cfg("unified_panel"):
                return None
            snap = _panel.snapshot(chat_id)
            if not snap:
                if report_empty:
                    # 同上：只在终局帧报（seed / 中间帧的面板为空是**正常**的）
                    _log_empty_panel_once(chat_id)
                return None
            # v0.7.4 P1：终局帧若快照已无过程数据（长任务多回合交错被遮蔽），
            # 不再渲染「有标题、展开却空白」的空 shell；状态色由页脚承载。
            _has_process = bool(snap.get("tools") or snap.get("rounds")
                                or str(snap.get("reasoning") or "").strip())
            if not _has_process and report_empty:
                _log_empty_panel_once(chat_id)
                return None
            steps = [
                _cards.tool_step(
                    str(t.get("name") or "tool"),
                    status=str(t.get("status") or "ok"),
                    duration_ms=t.get("duration_ms"),
                    preview=str(t.get("preview") or ""),
                    theme=_ld_theme(),
                )
                for t in (snap.get("tools") or [])
            ]
            return _cards.unified_panel(
                reasoning=str(snap.get("reasoning") or ""),
                rounds=snap.get("rounds") or [],
                include_reasoning_text=show_reasoning,
                tools=steps,
                expanded=_cfg("panel_expanded"),
                status=snap.get("status"),
                summary=cls._ld_panel_summary(snap),
                max_reasoning_chars=_cfg_int("max_reasoning_chars", _cards.MAX_REASONING_CHARS),
                max_tool_chars=_cfg_int("max_tool_result_chars", _cards.MAX_TOOL_RESULT_CHARS),
                max_steps=_cfg_int("max_panel_steps", _cards.MAX_PANEL_STEPS),
            )
        except Exception:
            logger.warning("[larkdeck] 面板渲染失败，跳过", exc_info=True)
            return None

    # ---------------------------------------------------------------- 卡片构造
    def _ld_fit_structured_card(self, view: "_cardview.CardView") -> Dict[str, Any]:
        """结构化卡的**分级降载**（V4.11）：超飞书硬上限就按 legacy 同序丢装饰 ——
        面板 → 页脚 → 裸卡（**正文永不截断**：截断会让用户以为模型就说了这么多）。

        为什么必须有：legacy 车道有 `fit_reply_card` 的三级阶梯，而结构化卡一次成型
        （`entity_skeleton`）⇒ 长正文那一侧没有任何退路（真机会整卡被拒/白丢正文）。
        判据用 `cards.card_bytes`（与服务端同口径）与递归元素数。
        """
        # ⚠️ **tier 是「上限」，不是「取值」**（审计 B 阻断项实测）：调用方可能已经因为
        # `unified_panel=false` / `footer=false` / 「本条消息没有任何过程数据」（V4.15 系统提示
        # 不出空面板）把开关关掉了。早先这里无条件写 True ⇒ 那些开关在 `send()`/`edit_message()`
        # 与帧路径上被**静默违反**（用户点开空面板 / 配置关不掉页脚），而单测只测「有数据 + 默认开」。
        requested_panel = bool(view.panel_enabled)
        requested_footer = bool(view.footer_enabled)
        tiers = (("ok", True, True), ("no-panel", False, True), ("bare", False, False))
        card: Dict[str, Any] = {}
        for name, panel_on, footer_on in tiers:
            view.panel_enabled = bool(panel_on and requested_panel)
            view.footer_enabled = bool(footer_on and requested_footer)
            card = _cards.apply_text_profile(_cardview.entity_skeleton(view),
                                             _cfg_raw("text_profile"))
            if (_cards.card_bytes(card) <= _cards.FEISHU_CARD_BYTE_LIMIT
                    and _cards.count_elements(card) <= _cards.FEISHU_ELEMENT_LIMIT):
                if name != "ok":
                    _log_degrade_once(name, _cards.count_elements(card), _cards.card_bytes(card))
                return card
        return card          # 裸卡都超限：交给调用方判失败（宁可整条回落纯文本）

    def _ld_render_card(self, chat_id: str, content: str, *, streaming: bool,
                        status: str, panel: Optional[Dict[str, Any]],
                        footer: Optional[str], started: Optional[float] = None,
                        message_id: Optional[str] = None,
                        turn_card: bool,
                        status_locked: bool = False) -> Dict[str, Any]:
        """**非流式车道**（`send()` / `edit_message()`）的卡片 JSON。

        为什么必须有这一层（V4.4，真机截图发现）：`structured` 只覆盖了 native 流式卡与
        收尾整卡，`send()`/`edit_message()` 这两条**回落车道**还在走旧 markdown 面板 ——
        用户 2026-09-21 的 `/stop` 回复截图就是证据：工具名是旧的（`Load skill`/`Search`/
        `Run command`）、没有 22px 细节缩进、页脚没有时长，而且**推理正文照样上卡**
        （`show_reasoning=false` 被绕过 —— 违反 §9.3「show_reasoning 全车道」）。

        规则：
          * 引擎是 ``structured`` ⇒ 用**同一棵元素树**（:func:`_cardview.entity_skeleton`），
            面板/页脚/状态头与流式卡逐字段同源；`config.streaming_mode` 按调用方给的
            ``streaming`` 落值（非流式为 false）。
          * 超**元素/字节墙**（:func:`_ck_create_wall`）⇒ 退回旧渲染器：它会分级丢装饰
            （面板 → 页脚 → 裸卡），而结构化的元素树**建出来就定死**、没有分级余地 ——
            这里宁可退回旧观感，也不能让整条消息发不出去。
          * 旧渲染器同时负责 ``visual_engine`` 未接管的路径（DEGRADE 车道）。
        """
        # v0.7.21：内核「自我改进回顾」通知是一串 ` · ` 拼到底（用户 2026-10-17 反馈"读不动"）。
        # 只对**非回合**消息做重排：回合正文一个字都不许动。纯函数、非本通知原样返回。
        if not turn_card:
            content = _cards.reformat_review_summary(content)
        if _ld_visual_engine() == "structured":
            try:
                if turn_card and not status_locked:
                    status = _ld_view_status(chat_id, default=status)
                view = self._ld_cardview(chat_id, content, status=status,
                                        started=started, message_id=message_id)
                # V4.15：非流式车道（`send()`/`edit_message()`）本条消息**没有任何过程数据**时
                # 不出面板 —— 系统提示类（"Gateway online…" / 命令回复）过去会带一个
                # 「执行详情」空面板，点开什么都没有（用户明确说冗余，要旧形态）。
                if not turn_card:
                    # Design D：非回合 = 静默消息卡（面板/状态头/页脚都不留）。
                    # ⚠️ 只把 footer 置空不够：`entity_skeleton` 会写 `view.footer or " "`，
                    # 用户会看到一行空页脚（B 路实测）⇒ 必须关 footer_enabled。
                    view.panel_enabled = False
                    view.header_enabled = False
                    view.footer_enabled = False
                    view.footer = None
                elif not _panel_has_data(chat_id):
                    view.panel_enabled = False
                if turn_card and footer:
                    # 调用方已经算好的页脚优先（它是**当下**的值）；空则保留视图自己那份
                    view.footer = footer
                card = _cardview.entity_skeleton(view)
                card["config"]["streaming_mode"] = bool(streaming)
                # 与 legacy 车道同一层保护（审计 B 中-2）：设备字号档位必须也作用在
                # 结构化整卡上，否则 text_profile=mobile_friendly/large 时收尾会掉字号。
                card = self._ld_fit_structured_card(view)
                card["config"]["streaming_mode"] = bool(streaming)
                if _ck_create_wall(card) is None:
                    return card
                _log_degrade_once("static-wall", _cards.count_elements(card),
                                  _cards.card_bytes(card))
            except Exception:
                logger.warning("[larkdeck] 结构化静态卡渲染失败，退回旧面板", exc_info=True)
        if not turn_card:
            return self._ld_build_card(content, streaming=streaming, panel=None, footer=None)
        return self._ld_build_card(content, streaming=streaming, panel=panel, footer=footer)

    @classmethod
    def _ld_build_card(cls, content: str, *, streaming: bool,
                       panel: Optional[Dict[str, Any]],
                       footer: Optional[str]) -> Dict[str, Any]:
        """构造回复卡，超字节预算时**分级丢装饰**（面板 → 页脚 → 裸卡 → 只留状态小面板）。

        为什么不截断正文：官方把 native 流式下的长度责任明确推给适配器，而官方
        ``send()`` 本身会分块 —— 正文过大时正确做法是让卡片发送失败、由核心的
        fail-open 链回落到官方分块（退化成多条纯文本，但**答案完整**）。
        静默截断会让用户以为模型就说了这么多。
        """
        _ld_card_status_header_enabled()  # V0：生产读取配置；V2 前无观感差异
        card, tier = _cards.fit_reply_card(
            content, streaming=streaming, panel=panel, footer=footer,
            # 客户端打字机（只对流式帧有意义）：0 = 不带这个字段
            print_frequency_ms=_print_frequency_ms(),
        )
        # P1b：设备字号档位只改 config.style + 元素 text_size 引用；off/未知档位不动卡片。
        card = _cards.apply_text_profile(card, _cfg_raw("text_profile"))
        if tier != "ok":
            # 把元素数一起打出来：降载可能是**字节**触发的、也可能是**元素数**触发的
            # （飞书硬上限 200，真机实测 202 就被 230099/11310 拒），
            # 光看档位名分不出是哪一种，而两者的处置完全不同（后者要收轮数/步数）。
            _log_degrade_once(tier, _cards.count_elements(card), _cards.card_bytes(card))
        return card

    # ---------------------------------------------------------------- 发送原语
    async def _ld_reuse_boundary_card(self, chat_id: str, content: str, *, status: str,
                                      panel: Optional[Dict[str, Any]], footer: Optional[str],
                                      rec: Dict[str, Any]) -> Any:
        """把**同一回合**的终稿整卡写回边界那张卡（V082）；任何一步不成就返回 ``None``。

        调用方（``send()``）在拿到 ``None`` 时照旧新开一张 —— 这是**绝不丢消息**的底线：
        整卡 patch 失败 / 卡片被撤回 / 卡片结构不兼容，都退化成今天的行为，不会更坏。

        为什么只 patch 不「续流」：审批边界之后上游把 native 流降级为一次性 ``send()``
        （`stream_consumer._degrade_native_to_buffered_send`），没有后续帧可续；
        整卡 patch 一次性把正文 + 面板 + 页脚 + 状态色全部对齐（与 structured 收尾帧
        走的是**同一个** ``_ld_update_card``，那条路已在生产里跑）。
        """
        message_id = str(rec.get("message_id") or "")
        if not message_id:
            return None
        try:
            card = self._ld_render_card(
                chat_id, content, streaming=False, status=status, panel=panel,
                footer=footer, started=rec.get("t0"), message_id=message_id,
                turn_card=True, status_locked=True)
            result = await self._ld_update_card(chat_id, message_id, card)
        except Exception as exc:             # pragma: no cover - 卡片失败绝不能丢消息
            logger.warning("[larkdeck] 边界续写整卡 patch 异常，回落新建: %s", exc,
                           exc_info=True)
            self._ld_boundary_card_drop(chat_id)
            return None
        if result is None or not getattr(result, "success", False):
            logger.warning("[larkdeck] 边界续写整卡 patch 未成功（%s），回落新建",
                           getattr(result, "error", "unknown"))
            self._ld_boundary_card_drop(chat_id)
            return None
        self._ld_boundary_card_drop(chat_id)
        self._ld_track(message_id, chat_id, turn_card=True)
        self._ld_note_text(message_id, content)
        self._ld_hb_note_final(chat_id)
        _log_outbound("card", chat_id, content, message_id)
        logger.info("[larkdeck] 边界续写：本回合终稿写回原卡（chat=%s mid=%s 长度=%d）"
                    "—— 未新开卡片", chat_id, message_id[-6:] or "-", len(str(content or "")))
        return result

    async def _ld_send_card(self, chat_id: str, card: Dict[str, Any], *,
                            reply_to: Optional[str] = None,
                            metadata: Optional[Dict[str, Any]] = None) -> Any:
        """复用父类适配器的发送原语（含重试 / 限流 / token 处理）。

        ⚠️ **R9 审计「中-1」的落点之一：真的发出去一张卡，就在这里记一笔。**
        以前账本只在 ``_ld_stream_frame`` 里记，于是非 native 的官方卡片路径
        （``send()`` 首发、``send_clarify`` 澄清卡、``/stop`` 之后的补发）**写了卡却一个数都不加**；
        而 ``/larkdeck status`` 存在的唯一理由就是回答「插件到底在不在动」—— 那种情况下它会一边报
        「入站心跳：累计 42 条消息」、一边报「最近写卡：无记录」，而用户 DM 里明明躺着一张卡
        （审计实测 ``work/ledger_probe.py`` A 段：``send()`` 成功 ⇒ 三行全「无记录」）。
        判据仍然是「**真的发出去了一张卡**」：``success`` 为真**且**拿到 ``message_id``。
        剩下那半边（`success` 但没有 `message_id`）必须**不记** —— 那种卡在飞书侧没有落点，
        「脚本调用成功」不等于「用户看到了东西」，记成写卡就是本项目的头号病（绿而无判别力）。
        """
        response = await self._feishu_send_with_retry(
            chat_id=chat_id, msg_type="interactive",
            payload=json.dumps(card, ensure_ascii=False),
            reply_to=reply_to, metadata=metadata,
        )
        result = self._finalize_send_result(response, "larkdeck card send failed")
        if getattr(result, "success", False) and getattr(result, "message_id", ""):
            _context.note_frame_ok()
            # 出站留痕（与 send() 出口同一判据：success 且拿到 message_id）：
            # 澄清卡走的就是这条 _ld_send_card，没有这行日志，点击丢失时
            # 「卡到底有没有发出去」就不可证伪。限流在 _log_outbound 内部。
            # ⚠️ 2.0 卡的元素在 `body.elements`（structured 车道/澄清卡都是），
            # 只读顶层 `elements` 会把所有 2.0 出站记成**空前置** —— 而这条日志的全部意义
            # 就是拿前置对照用户截图（2026-09-24 单测抓到：结构化默认下卡片出站长这样）。
            _parts = card.get("elements")
            if not isinstance(_parts, list):
                _body = card.get("body")
                _parts = _body.get("elements") if isinstance(_body, dict) else []
            _log_outbound("card", chat_id, "".join(
                str(part.get("content", ""))
                for part in (_parts or []) if isinstance(part, dict)
            ), result.message_id)
        return result

    async def _ld_update_card(self, chat_id: str, message_id: str, card: Dict[str, Any]) -> Any:
        """把 ``interactive`` 卡片整卡替换（瞬态错误退避重试）。

        必须走 **patch** 接口：``message.update`` 只收文本/帖子，卡片会被飞书拒
        （``[230001] invalid msg_type``，三种卡片方言真机实测均如此）。

        ``_ld_send_card`` 复用的内置发送原语自带重试，**patch 这条没有** —— 而它的失败
        代价最高（整回合掉 native，见 ``_TRANSIENT_CODES`` 的说明）。所以这里补一层
        **只对瞬态码**的重试；非瞬态错误立刻返回，让内核按既有 fail-open 链回落。

        ⚠️ **R9 审计「中-1」的落点之二**：整卡替换成功了就在这里记一笔（与 ``_ld_send_card``
        同一条判据）。它覆盖的**所有**调用点 —— native 的 patch 帧、CardKit 的收尾帧、
        DEGRADE 车道的整卡补写、非 native 的 ``edit_message``、``/stop`` 的中止重绘 ——
        所以帧路径里那几句 ``note_frame_ok()`` 被删掉了：**一次写只记一笔**由构造保证，
        而不是靠「记得别在调用方也写一遍」这种纪律（那种纪律会在下一个调用点静默失守）。
        """
        content = json.dumps(card, ensure_ascii=False)
        result: Any = None
        for attempt in range(len(_TRANSIENT_BACKOFF) + 1):
            request = self._ld_build_patch_request(message_id=message_id, content=content)
            response = await self._run_blocking(self._client.im.v1.message.patch, request)
            result = self._finalize_send_result(response, "larkdeck card patch failed")
            if getattr(result, "success", False):
                # 重试次数**不**进账本：账本记的是「这一次真的写出去了」，不是「发了几次 HTTP」
                # （口径见 `context.note_frame_ok` 与 README「写卡帧数」一条）。
                _context.note_frame_ok()
                return result
            if _ld_response_code(response) in _WITHDRAWN_CODES:
                # **撤回守卫**（R5）：这张消息没了（被撤回/删除，或 id 非法）⇒ 标死 + 清追踪，
                # 之后不再往它写。**绝不在这里另建卡**（我们自己补发会造成「DM 两张卡」）；
                # 要不要把内容送到用户面前，交给核心按既有 fail-open 决定。
                self._ld_drop_message(message_id, _ld_response_code(response))
                return result
            if _ld_response_code(response) not in _TRANSIENT_CODES:
                return result
            if attempt < len(_TRANSIENT_BACKOFF):
                delay = _TRANSIENT_BACKOFF[attempt]
                logger.info("[larkdeck] 卡片更新命中瞬态错误码 %s，%.1fs 后重试（第 %d 次）",
                            _ld_response_code(response), delay, attempt + 1)
                await asyncio.sleep(delay)
        return result

    def _ld_build_patch_request(self, *, message_id: str, content: str) -> Any:
        """构造 patch 请求对象（SDK 懒加载；测试替身可在实例上覆写本方法）。"""
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        body = PatchMessageRequestBody.builder().content(content).build()
        return PatchMessageRequest.builder().message_id(message_id).request_body(body).build()

    # -------------------------------------------------------------------- send
    def _ld_send_is_turn(self, chat_id: str, content: str,
                         metadata: Optional[Dict[str, Any]], guarded: bool) -> bool:
        """**Design D 定版**（v0.7.3）：``send()`` 这条消息是不是某个回合的产出。

        定版口径是「**默认回合 + 已知系统提示负清单**」：
          1. ``_interim_send=True``（上游中途播报）⇒ 非回合；
          2. 命中 ``_ld_is_system_notice(content)``（网关/更新/DB/cron/后台完成等已知
             系统提示前缀）⇒ 非回合；
          3. 其余一律**回合** —— 非 native 真终稿（含 boundary/queued/无标记）、命令回复
             （带 ``notify``）、非命令控制回复都保持页脚/状态词，一个字不动。
        为什么默认回合：旧版（Design B/C）默认非回合时，非 native 真终稿（无 metadata 标记）
        会静默丢 ✅，且现有 6 类 `/stop` 回落全断；系统提示则用**来源可枚举的前缀**识别。
        """
        md = metadata if isinstance(metadata, dict) else {}
        if md.get("_interim_send") is True:
            return False
        return not _ld_is_system_notice(content)

    # ------------------------------------------------------ V075 心跳合卡（P0）
    @staticmethod
    def _ld_hb_result() -> Any:
        """心跳 send 的返回：成功但**故意不带 message_id**。

        上游 `_run_agent_notify_long_running` 只有拿到非空 message_id 才会在下一拍走
        `edit_message()`；而不带 metadata 的 edit 会让插件只能靠文本猜，最终可能对主卡
        做整卡 patch（关闭 CardKit 流式会话 / 清空答案 / 把终态卡翻回 processing）。
        返回空 id ⇒ 上游每 180s 只会继续调 `send()`，效果全部由本函数内部完成。
        """
        return SimpleNamespace(success=True, message_id="", error=None)

    def _ld_hb_log(self, chat: str, reason: str, *, mid: str = "",
                   code: int = 0) -> None:
        """心跳路径的 30s 限流日志（chat + reason）；有界，不每拍刷屏。"""
        now = time.monotonic()
        key = f"{str(chat)}|{reason}|{int(code)}"
        if now - float(_LD_HB_LOGGED.get(key) or 0.0) < _LD_HB_LOG_INTERVAL_S:
            return
        _LD_HB_LOGGED[key] = now
        for stale, stamp in list(_LD_HB_LOGGED.items()):
            if now - float(stamp or 0.0) > _LD_HB_LOG_INTERVAL_S * 4:
                _LD_HB_LOGGED.pop(stale, None)
        logger.info("[larkdeck] 心跳 %s chat=%s mid=%s code=%s",
                    reason, chat, (mid[-6:] if mid else ""), code)

    def _ld_hb_candidates(self, chat: str) -> List[str]:
        """该 chat 当前**唯一**可写面板的 structured 主卡 key 列表。

        只从 `_ld_streams` 取（finalize/`/stop` 会 pop）；`_ld_state` 里 turn_card=True 的卡
        在非 native 终稿后不会自动清，不能作为「active」判据。返回多于一个时调用方 fail-closed。
        """
        chat = str(chat or "").strip()
        if not chat:
            return []
        lock = getattr(self, "_ld_lock", None)
        streams = getattr(self, "_ld_streams", None)
        if lock is None or not isinstance(streams, dict):
            return []
        with lock:
            keys: List[str] = []
            for key, state in list(streams.items()):
                if not isinstance(state, dict):
                    continue
                if str(state.get("chat_id") or "") != chat:
                    continue
                if state.get("engine") != "structured":
                    continue
                if state.get("engine_stamp") == "degraded":
                    continue
                if not state.get("card_id") or not state.get("message_id"):
                    continue
                keys.append(str(key))
            return keys

    def _ld_stream_count_for_chat(self, chat: str) -> int:
        """该 chat 当前所有 active native 流的数量（含 degraded / patch 车道）。

        P0 fail-closed 口径：总数 >1 时**一律抑制**心跳（没有 turn id 无法判断该标哪张）。
        """
        chat = str(chat or "").strip()
        lock = getattr(self, "_ld_lock", None)
        streams = getattr(self, "_ld_streams", None)
        if not chat or lock is None or not isinstance(streams, dict):
            return 0
        with lock:
            return sum(1 for state in streams.values()
                       if isinstance(state, dict)
                       and str(state.get("chat_id") or "") == chat
                       and state.get("message_id"))

    def _ld_any_stream_for_chat(self, chat: str) -> bool:
        """该 chat 是否还有任何 active native 流（含 degraded / patch 车道）。"""
        return self._ld_stream_count_for_chat(chat) > 0

    # ------------------------------------------------- V082 边界续写（回合没结束）
    def _ld_note_boundary_card(self, chat: str, state: Dict[str, Any], *, status: str) -> None:
        """记下「被上游边界收尾、但回合还没结束」的那张卡（V082）。

        只在 ``status == waiting`` 时登记 —— 也就是 :func:`_panel_running_tool` 判定
        「面板里还有 running 工具」的那一帧。上游的**审批边界**就是这样：它给流式卡发
        finalize=True（`stream_consumer._handle_approval_boundary`），然后把 native 流
        降级成「got_done 时一次 send()」。那一条终稿如果没有这张登记就只能新开一张卡 ——
        用户看到的正是「两张卡 + 同一批工具步骤各画一遍」（2026-10-04 截图）。

        登记的是 **hook turn_id**（``panel_gate_turn`` / 面板快照同源），续写时用它比
        「还是不是同一个回合」；比时间可靠（审批可能等很久），所以 TTL 只当兜底。
        """
        chat = str(chat or "").strip()
        mid = str(state.get("message_id") or "")
        if not chat or not mid or status != _LD_STATUS_WAITING:
            return
        try:
            snap = _panel.snapshot(chat) or {}
        except Exception:                    # pragma: no cover - 防御性
            snap = {}
        rec = {
            "message_id": mid,
            # ⚠️ 回合身份取**此刻快照**的 hook turn_id，`panel_gate_turn` 只当兜底：
            #    seed 帧早于 `on_stream_start`（实测约 8s，见 `_LD_PANEL_GATE_TTL_S` 的注释），
            #    所以 seed 时记下的 `panel_gate_turn` 常常还是**上一回合**的 id —— 拿它登记
            #    会让续写复核必然对不上（登记成 turn0、此刻快照是 turn1）⇒ 修复静默失效。
            "turn": str(snap.get("turn_id") or state.get("panel_gate_turn") or ""),
            "t0": state.get("t0"),
            "at": time.monotonic(),
        }
        with self._ld_lock:
            table = getattr(self, "_ld_boundary_cards", None)
            if not isinstance(table, dict):
                table = self._ld_boundary_cards = {}
            if len(table) > 256:             # 有界（长跑不许积累）
                for stale in sorted(table, key=lambda k: float(table[k].get("at") or 0))[:64]:
                    table.pop(stale, None)
            table[chat] = rec

    def _ld_boundary_card_target(self, chat: str) -> Optional[Dict[str, Any]]:
        """该 chat 还在**同一回合**里的续写目标卡；没有/已换回合/超时 → ``None``。

        fail-closed：两边 turn_id 只要有一个是空串就**不**复用（老版本 Hermes 没有
        hook turn_id 时退回「新开一张」的旧行为，绝不把别的回合的正文写进旧卡）。
        失效的登记当场清掉，不留给下一回合误用。
        """
        chat = str(chat or "").strip()
        if not chat:
            return None
        with self._ld_lock:
            table = getattr(self, "_ld_boundary_cards", None)
            rec = table.get(chat) if isinstance(table, dict) else None
        if not isinstance(rec, dict):
            return None
        if not rec.get("message_id") or time.monotonic() - float(rec.get("at") or 0) > \
                _LD_BOUNDARY_CARD_TTL_S:
            self._ld_boundary_card_drop(chat)
            return None
        want = str(rec.get("turn") or "")
        try:
            snap = _panel.snapshot(chat) or {}
        except Exception:                    # pragma: no cover - 防御性
            snap = {}
        if not want or str(snap.get("turn_id") or "") != want:
            # 换回合（或两边都拿不到 turn_id）⇒ 这张卡不是本回合的续写目标。
            self._ld_boundary_card_drop(chat)
            return None
        return rec

    def _ld_boundary_card_drop(self, chat: str) -> None:
        with self._ld_lock:
            table = getattr(self, "_ld_boundary_cards", None)
            if isinstance(table, dict):
                table.pop(str(chat or "").strip(), None)

    def _ld_hb_note_final(self, chat: str) -> None:
        """记录一次真实终态/`/stop`：在安静窗口内，在飞心跳不再补中间卡。"""
        chat = str(chat or "").strip()
        if not chat:
            return
        now = time.monotonic()
        lock = getattr(self, "_ld_lock", None)
        if lock is None:
            return
        with lock:
            recent = getattr(self, "_ld_recent_final", None)
            if not isinstance(recent, dict):
                return
            recent[chat] = now
            if len(recent) > _LD_HB_CARD_MAX:
                cutoff = now - _LD_HB_FINAL_QUIET_S
                for stale in [k for k, v in recent.items() if float(v or 0.0) < cutoff]:
                    recent.pop(stale, None)
                while len(recent) > _LD_HB_CARD_MAX:
                    oldest = min(recent.items(), key=lambda kv: float(kv[1] or 0.0))
                    recent.pop(oldest[0], None)

    def _ld_hb_recent_final(self, chat: str) -> bool:
        chat = str(chat or "").strip()
        lock = getattr(self, "_ld_lock", None)
        recent = getattr(self, "_ld_recent_final", None)
        if not chat or lock is None or not isinstance(recent, dict):
            return False
        with lock:
            stamp = float(recent.get(chat) or 0.0)
        return bool(stamp and (time.monotonic() - stamp) < _LD_HB_FINAL_QUIET_S)

    def _ld_hb_card_entry(self, chat: str) -> Any:
        """读取/淘汰专用心跳卡表项；返回 (mid, 时刻) 或 None。"""
        chat = str(chat or "").strip()
        lock = getattr(self, "_ld_lock", None)
        cards = getattr(self, "_ld_hb_cards", None)
        if not chat or lock is None or not isinstance(cards, dict):
            return None
        now = time.monotonic()
        with lock:
            if len(cards) > _LD_HB_CARD_MAX:
                for stale, value in list(cards.items()):
                    if now - float((value or ("", 0.0))[1] or 0.0) > _LD_HB_CARD_TTL_S:
                        cards.pop(stale, None)
            item = cards.get(chat)
            if item and now - float(item[1] or 0.0) > _LD_HB_CARD_TTL_S:
                cards.pop(chat, None)
                return None
            return item

    def _ld_hb_card_set(self, chat: str, message_id: str) -> None:
        chat = str(chat or "").strip()
        lock = getattr(self, "_ld_lock", None)
        cards = getattr(self, "_ld_hb_cards", None)
        if not chat or not message_id or lock is None or not isinstance(cards, dict):
            return
        now = time.monotonic()
        with lock:
            if chat not in cards and len(cards) >= _LD_HB_CARD_MAX:
                oldest = min(cards.items(),
                             key=lambda kv: float((kv[1] or ("", 0.0))[1] or 0.0))
                cards.pop(oldest[0], None)
            cards[chat] = (str(message_id), now)

    def _ld_hb_card_drop(self, chat: str) -> None:
        lock = getattr(self, "_ld_lock", None)
        cards = getattr(self, "_ld_hb_cards", None)
        if lock is None or not isinstance(cards, dict):
            return
        with lock:
            cards.pop(str(chat or "").strip(), None)

    def _ld_seed_key(self, chat: str, turn_id: str) -> str:
        chat = str(chat or "").strip()
        tid = str(turn_id or "").strip()
        return f"{chat}:{tid}" if chat and tid else ""

    def _ld_seed_is_reseed(self, chat: str, turn_id: str) -> bool:
        """这个 seed 是否与最近一次成功 seed 是**同一个 consumer 回合**（boundary 重开）。"""
        key = self._ld_seed_key(chat, turn_id)
        lock = getattr(self, "_ld_lock", None)
        seed_keys = getattr(self, "_ld_seed_keys", None)
        if not key or lock is None or not isinstance(seed_keys, dict):
            return False
        now = time.monotonic()
        with lock:
            item = seed_keys.get(str(chat or "").strip())
            return bool(item and item[0] == key
                        and now - float(item[1] or 0.0) < _LD_HB_CARD_TTL_S)

    def _ld_seed_note(self, chat: str, turn_id: str) -> None:
        key = self._ld_seed_key(chat, turn_id)
        lock = getattr(self, "_ld_lock", None)
        seed_keys = getattr(self, "_ld_seed_keys", None)
        if not key or lock is None or not isinstance(seed_keys, dict):
            return
        now = time.monotonic()
        with lock:
            key_chat = str(chat or "").strip()
            if key_chat not in seed_keys and len(seed_keys) >= _LD_HB_CARD_MAX:
                oldest = min(seed_keys.items(),
                             key=lambda kv: float((kv[1] or ("", 0.0))[1] or 0.0))
                seed_keys.pop(oldest[0], None)
            seed_keys[key_chat] = (key, now)

    def _ld_panel_is_stale(self, chat: str, state: Optional[Dict[str, Any]]) -> bool:
        """V075 P2 加固：seed 后、新回合面板清空前，当前 snapshot 是否还是上一回合的。

        判据只做「变/没变」：seed 时记下 snapshot 的 hook `turn_id`；同一 turn_id 且仍有
        过程数据 ⇒ 还没换回合 ⇒ 任何写 panel 的路径都必须 no-op。turn_id 变化、snapshot
        清空、或超过 TTL（老版本无 hook turn_id 的兜底）⇒ 放行。
        """
        if not isinstance(state, dict) or "panel_gate_turn" not in state:
            return False
        try:
            snap = _panel.snapshot(str(chat or "")) or {}
        except Exception:      # pragma: no cover - 面板守卫绝不许把帧路径炸掉
            return False
        if not snap:
            return False
        has_process = bool(snap.get("tools") or snap.get("rounds")
                           or str(snap.get("reasoning") or "").strip()
                           or snap.get("status"))
        if not has_process:
            return False
        if str(snap.get("turn_id") or "") != str(state.get("panel_gate_turn") or ""):
            return False
        at = float(state.get("panel_gate_at") or 0.0)
        if not at or (time.monotonic() - at) > _LD_PANEL_GATE_TTL_S:
            return False
        return True

    def _ld_hb_chat_lock(self, chat: str) -> "asyncio.Lock":
        """per-chat 专用心跳卡锁：并发两拍 send 不能各建一张（审计 A 复现）。"""
        locks = getattr(self, "_ld_hb_locks", None)
        if not isinstance(locks, dict):
            locks = {}
            self._ld_hb_locks = locks
        key = str(chat or "").strip()
        lock = locks.get(key)
        if lock is None:
            # ⚠️ 锁表**不做容量淘汰**：asyncio.Lock 没有“是否还有 waiter”的公开面，
            # 摘掉一个已解锁但仍有 waiter 的锁会让同一 chat 同时出现两个持有者
            # （审计 E 复现）。键是 chat，量级由会话数决定；宁可保留也不破坏互斥。
            lock = locks[key] = asyncio.Lock()
        return lock

    async def _ld_hb_dedicated(self, chat: str, content: str) -> Any:
        """无 active 主卡时：**只建一张**专用静默卡，后续每拍复用同一张。"""
        chat = str(chat or "").strip()
        async with self._ld_hb_chat_lock(chat):
            entry = self._ld_hb_card_entry(chat)
            mid = str((entry or ("", 0.0))[0] or "")
            # V083：卡面用归一化短句（「⏳ 正在执行 terminal · 第 12 轮」），**绝不**把上游
            # 原文贴上去 —— 原文只进日志（与 `_ld_hb_merge_stream` 同口径；这条是本地化
            # 心跳的观感边界：中文客户端不该看到 `⏳ Working — 10 min — iteration 12`）。
            _card_body = str((_ld_hb_note(content) or {}).get("content") or content or "")
            card = self._ld_render_card(
                chat, _card_body, streaming=False, status="completed", panel=None,
                footer=None, turn_card=False, status_locked=True)
            # 锁内、发送前重查：等锁期间可能已经 finalize/有新 active 流（在飞竞态）。
            if self._ld_hb_recent_final(chat) or self._ld_any_stream_for_chat(chat):
                self._ld_hb_log(chat, "专用卡抑制（等锁期间已终态/有 active）")
                return self._ld_hb_result()
            if mid:
                # ⚠️ 不能再用 `_ld_known(mid) is not None` 作前置：`_ld_state` 满 512 时会按
                # 最近活动淘汰，但消息还在飞书侧；那种情况下仍应 patch 同一张，而不是新建。
                res = await self._ld_update_card(chat, mid, card)
                if res is not None and getattr(res, "success", False):
                    if self._ld_hb_recent_final(chat) or self._ld_any_stream_for_chat(chat):
                        if self._ld_known(mid) is None:
                            self._ld_track(mid, chat, turn_card=False)
                        self._ld_hb_card_set(chat, mid)
                        self._ld_hb_log(chat, "专用卡更新落地时已终态/有 active，标记 orphan",
                                        mid=mid)
                        return self._ld_hb_result()
                    if self._ld_known(mid) is None:
                        self._ld_track(mid, chat, turn_card=False)   # 被淘汰过：补回追踪
                    self._ld_hb_card_set(chat, mid)
                    self._ld_hb_log(chat, "专用卡更新", mid=mid)
                    return self._ld_hb_result()
                if self._ld_known(mid) is None:
                    self._ld_hb_card_drop(chat)   # 被撤回/删除：下一拍允许重建一张
                self._ld_hb_log(chat, "专用卡更新失败", mid=mid,
                                code=int(getattr(res, "code", 0) or 0))
                return self._ld_hb_result()
            res = await self._ld_send_card(chat, card)
            new_mid = str(getattr(res, "message_id", "") or "") if res is not None else ""
            if res is not None and getattr(res, "success", False) and new_mid:
                self._ld_track(new_mid, chat, turn_card=False)
                self._ld_hb_card_set(chat, new_mid)
                if self._ld_hb_recent_final(chat) or self._ld_any_stream_for_chat(chat):
                    self._ld_hb_log(chat, "专用卡落地时已终态/有 active，标记 orphan",
                                    mid=new_mid)
                    return self._ld_hb_result()
                self._ld_hb_log(chat, "专用卡新建", mid=new_mid)
                # T5-U5：出站留痕必须与卡面一致（上游原文已由 `_ld_hb_dispatch` 记过）。
                _log_outbound("card", chat, _card_body, new_mid)
                return self._ld_hb_result()
            self._ld_hb_log(chat, "专用卡新建失败",
                            code=int(getattr(res, "code", 0) or 0))
            return self._ld_hb_result()

    async def _ld_hb_merge_stream(self, chat: str, content: str) -> Any:
        """把心跳写进 active structured 主卡的 panel header；绝不碰 answer。

        V081：写进去的不是上游原文，而是 :func:`_ld_hb_note` 归一化后的双语短句
        （`⏳ 等待模型响应 · 第 5 轮` / `⏳ Waiting for the model · round 5`）。
        """
        keys = self._ld_hb_candidates(chat)
        if len(keys) != 1:
            self._ld_hb_log(chat, "无/多 active 主卡抑制")
            return self._ld_hb_result()
        # V084 C9 来源③：上游心跳本身就是「这个回合还在动」的证据（心跳只写标题、
        # 绝不写状态词；这里只刷新独立的活动时间戳）。
        self._ld_note_activity(chat)
        key = keys[0]
        lock = self._ld_card_lock(key)
        if lock.locked():
            self._ld_hb_log(chat, "帧锁忙，本拍跳过")
            return self._ld_hb_result()
        try:
            async with lock:
                state = self._ld_stream_get(key)   # 锁内重读，绝不用锁外副本
                if not isinstance(state, dict) or str(state.get("chat_id") or "") != chat:
                    return self._ld_hb_result()
                engine = str(state.get("engine") or "")
                card_id = str(state.get("card_id") or "")
                mid = str(state.get("message_id") or "")
                if (engine != "structured" or state.get("engine_stamp") == "degraded"
                        or not card_id or not mid):
                    self._ld_hb_log(chat, "主卡通道不可用抑制", mid=mid)
                    return self._ld_hb_result()
                if not _cfg("unified_panel"):
                    self._ld_hb_log(chat, "面板已关，心跳不写", mid=mid)
                    return self._ld_hb_result()
                if (state.get("ck_panel_missing") or state.get("ck_panel_dead")
                        or not state.get("ck_has_panel")):
                    self._ld_hb_log(chat, "主卡无面板元素，心跳不写", mid=mid)
                    return self._ld_hb_result()
                if self._ld_panel_is_stale(chat, state):
                    self._ld_hb_log(chat, "seed 面板未清，心跳不写", mid=mid)
                    return self._ld_hb_result()
                view = self._ld_cardview(
                    chat, str(state.get("last_rendered_body") or ""),
                    # V084：上游心跳也是**中间态**（`segment_final=False`）—— 状态词走唯一判据，
                    # 不再硬编码 processing（心跳只写面板标题/边框，页脚状态词不在这里写）。
                    status=self._ld_live_status(
                        chat_id=chat, key=key, message_id=mid,
                        segment_final=False) or "processing",
                    started=state.get("t0"), message_id=mid)
                if not getattr(view, "panel_enabled", False):
                    return self._ld_hb_result()
                note = _ld_hb_note(content)
                view.panel.title = _cardview.title_with_note(view.panel.title, note)
                partial, signature, round_updates = _ck_panel_partial_for_state(
                    view.panel, state)
                if signature == state.get("ck_panel_sig"):
                    self._ld_stream_put(key, {**state, "hb_title": note})
                    self._ld_hb_log(chat, "面板未变", mid=mid)
                    return self._ld_hb_result()
                seq = int(_ck_seq(state)) + 1
                res = await self._ld_ck_partial(card_id, "panel", partial, seq)
                if not res.ok:
                    updated = dict(state)
                    # ⚠️ 失败也必须推进序号（与 `_ld_ck_apply` 同纪律）：写请求可能已在
                    # 服务端消费，只是响应丢了；不推进会在下一拍复用同 seq 撞 200770，
                    # 甚至让随后的帧拿到 300317 被误判成整车道死法。
                    updated["ck_seq"] = int(seq)
                    if int(res.code) == 300313:
                        # panel 元素不在卡里（配置/结构分叉）：只标死，不动车道、不 fail。
                        updated["ck_panel_missing"] = True
                    elif int(res.code) in _CARD_DEATH_DECOR_CODES:
                        # v0.7.22：心跳（装饰写）先撞「元素通道到期」时也要**先续命**，
                        # 不能直接判死面板（判死的后果：心跳收工 + 帧路径照旧吃 300309）。
                        # 与帧路径共用同一个入口 `_ld_structured_degrade`（它内部续命优先）。
                        _revived = await self._ld_structured_degrade(
                            chat, state, updated,
                            str(state.get("last_rendered_body") or state.get("last") or " "),
                            int(res.code), status=_LD_STATUS_TOOL_RUNNING)
                        if not _revived:
                            updated["ck_panel_dead"] = int(res.code)
                    self._ld_stream_put(key, updated)
                    self._ld_hb_log(chat, "面板写失败", mid=mid, code=int(res.code))
                    return self._ld_hb_result()
                updated = {**state, "ck_seq": seq, "ck_panel_sig": signature,
                           "hb_title": note, **round_updates}
                _ck_window_note(updated, time.monotonic())
                self._ld_stream_put(key, updated)
                self._ld_hb_log(chat, "面板已写", mid=mid)
        except Exception:
            # 异常同样推进一次序号（保守：可能死在写请求之后）。
            try:
                st = self._ld_stream_get(key)
                if isinstance(st, dict):
                    self._ld_stream_put(key, {**st, "ck_seq": _ck_seq(st) + 1})
            except Exception:      # pragma: no cover - 守卫自身绝不抛
                pass
            logger.debug("[larkdeck] 心跳合卡异常（抑制本拍）", exc_info=True)
        return self._ld_hb_result()

    async def _ld_hb_dispatch(self, chat: str, content: str) -> Any:
        """心跳 send 的总入口；不抛、不回落 `super().send`、不新建中间卡（除唯一专用卡）。"""
        chat = str(chat or "").strip()
        # V081：上游原文只在这里落日志（每 180s 一拍）；卡面一律用归一化短句，
        # 排障要看原词（例如上游改了活动文案）就 grep 这一行。
        logger.info("[larkdeck] 上游心跳原文：%s", str(content or "").strip())
        try:
            keys = self._ld_hb_candidates(chat)
        except Exception:
            logger.debug("[larkdeck] 心跳候选查找异常（抑制本拍）", exc_info=True)
            return self._ld_hb_result()
        total_streams = self._ld_stream_count_for_chat(chat)
        if total_streams > 1:
            # 同 chat 多条 active（并发 session）：心跳没有 turn id，绝不能挑一条写。
            self._ld_hb_log(chat, "多 active 流抑制")
            return self._ld_hb_result()
        if len(keys) == 1:
            return await self._ld_hb_merge_stream(chat, content)
        if len(keys) > 1:
            self._ld_hb_log(chat, "多 active 主卡抑制")
            return self._ld_hb_result()
        if total_streams:
            self._ld_hb_log(chat, "有 active 但不可写，抑制")
            return self._ld_hb_result()
        if self._ld_hb_recent_final(chat):
            self._ld_hb_log(chat, "终态安静窗口抑制")
            return self._ld_hb_result()
        return await self._ld_hb_dedicated(chat, content)

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None, **kwargs: Any):
        """把回复渲染成卡片；任何一步出问题都回落到内置的纯文本发送。"""
        _ld_visual_engine()
        _ld_card_status_header_enabled()
        _ld_show_reasoning()
        # V083（v0.7.24）：ACP 压缩回执是代理注入的**非回合中间消息**（`_interim_send=True`），
        # 以前会被下面的非回合分支渲染成一张独立卡（真机 `📦 [ACP] Compressed …` 红框）。
        # 只剥「已知图标 + `[ACP]` + 空格」的整行 marker：marker 之后还有模型旁白就保留旁白；
        # marker-only（含两枚连排）整条丢弃。`acp_status` 多行报告块整条 fail-open。
        # 判据必须独立于 `cards`：关掉卡片也不该把回执变成一条纯文本消息。
        if isinstance(metadata, dict) and metadata.get("_interim_send") is True:
            _acp_clean, _acp_removed, _acp_block = _ld_strip_acp_notice(content)
            if _acp_block:
                _log_body_diag_once(
                    "acp-status-block",
                    "[larkdeck] ACP acp_status 报告块 fail-open（chat=%s）",
                    chat_id)
            elif _acp_removed:
                _log_body_diag_once(
                    "acp-compress-notice",
                    "[larkdeck] 过滤 ACP 回执（chat=%s 移除=%d 剩余=%r）",
                    chat_id, _acp_removed, _acp_clean[:60])
                if not _acp_clean:
                    return self._ld_hb_result()
                content = _acp_clean
            elif "[ACP]" in str(content or ""):
                # T5-U1②：带 `[ACP]` 但形状没匹配上（未知图标 / `[ACP]` 后缺空格 / 行内引用）
                # ⇒ 仍 fail-open 照常出卡，只留一条 60s 限流日志，别静默漏网。
                _log_body_diag_once(
                    "acp-unmatched",
                    "[larkdeck] 疑似 ACP 回执未匹配（chat=%s 前置=%r）",
                    chat_id, str(content).strip()[:40])
        # V075 P0：上游长任务心跳（默认 `⏳ Working — …` + `_interim_send=True`）在
        # 任何 guarded/内容改写之前处理；返回空 message_id，上游永不进入 edit 路径。
        # 这里只处理默认模式；generic 模式、非心跳 interim（告警/commentary）保持原行为。
        if (_ld_is_working_heartbeat(content, metadata)
                and _cfg("cards") and getattr(self, "_client", None)):
            try:
                return await self._ld_hb_dispatch(str(chat_id or "").strip(), content)
            except Exception:
                # 心跳不是用户消息正文：任何异常都只抑制本拍，绝不落 fallback 新建中间卡。
                logger.debug("[larkdeck] 心跳处理异常（抑制本拍）", exc_info=True)
                return self._ld_hb_result()
        # v0.7.0 P1：native seed 失败后的短窗口里，core 的 `_first_send` 传进来的
        # `content` 可能是 `_compose_frame_content()` 合成文本（含 terminal 命令/args）。
        # own 模式在这个窗口内只允许渲染 own 累积；空则渲染干净的流式占位卡，绝不把
        # 合成帧交给卡片或纯文本 fallback。
        guarded = (self._ld_body_source() == "own"
                   and self._ld_seed_failure_active(chat_id))
        if guarded:
            content = self._ld_own_text(str(chat_id or ""))
        fallback = lambda: super(LarkDeckMixin, self).send(  # noqa: E731
            chat_id, content, reply_to=reply_to, metadata=metadata, **kwargs,
        )
        if not _cfg("cards") or not getattr(self, "_client", None) or (not content and not guarded):
            _log_outbound("text", chat_id, locals().get("content", ""))
            return await fallback()
        try:
            # 首帧没有「已耗时」可言（这一帧就是起点），所以不带 ⏱；⏱ 由后续
            # edit_message 按 t0 计算。之前这里传的是 time.monotonic()，等于
            # 恒等于 0.0s —— 属于白占一个字段，顺手修掉。
            # R6a 审计中-3：`send()` 写的是**一条完整消息**（不是流式累积帧的中间态），
            # 所以卫生在这里安全 —— 不做的后果是「同一段模型输出在两条路径上长得不一样」：
            # 走 native 收尾的回合看到降级后的标题，掉到 `send()` 的回合还露着字面 `**` 与 H1。
            # 判据是「这份文本是不是**完整文本**」，不是「这是哪条路径」（见 cards.sanitize_markdown）。
            raw_content = content          # 形状判据只看**上游原样文本**（markdown 卫生会改写它）
            content = _sanitize_for_send(content)
            turn_card = self._ld_send_is_turn(chat_id, content, metadata, guarded)
            _log_turn_decision_once(chat_id, turn_card, guarded, metadata)
            # V083：审批/澄清边界之后上游把工具进度改走「进度气泡」（适配器 send），
            # 而那条 metadata **不带 `_interim_send`** ⇒ 会被判成回合、把命令块写进正文，
            # 还会被 V082 的续写写回原卡正文。形状 + 面板交叉验证命中就不出站：同一批
            # 工具行本来就在面板里（钩子 + 心跳），这条消息是**纯重复**。
            # 返回同心跳语义：成功但**故意不给 message_id** ⇒ 上游不会再去 edit 它。
            if not guarded and _is_core_progress_bubble(chat_id, raw_content):
                _log_body_diag_once(
                    "core-progress-bubble",
                    "[larkdeck] 上游工具进度气泡不建卡（chat=%s 前置=%r）",
                    chat_id, raw_content.strip()[:40])
                return self._ld_hb_result()
            if turn_card:
                _md = metadata if isinstance(metadata, dict) else {}
                # 预览（expect_edits 且不是终稿）⇒ processing 并锁状态；其余（终稿/无标记
                # 真回答）⇒ 本回合快照状态，缺省 completed（error/stopped 照常保留）。
                _preview = (_md.get("expect_edits") is True
                            and _md.get("notify") is not True)
                # V084：**收尾整卡**走唯一判据（`segment_final=True` ⇒ 乐观 ✅ / ❌ / ⛔ /
                # ⏸）；**非收尾整卡保持旧口径** processing —— 非 native 没有流状态，
                # "存活"无从判定，读快照会把上一回合的 error/completed 漏进预览
                # （A3-2/B3-2 的老纪律；非 native 车道本批只承诺不回归）。
                turn_status = (self._ld_live_status(chat_id=chat_id, segment_final=True)
                               or "completed") if not _preview else "processing"
                turn_footer = self._ld_footer(chat_id=chat_id, status=turn_status,
                                             turn_card=True)
                turn_panel = self._ld_panel(chat_id, report_empty=True)
            else:
                turn_status, turn_footer, turn_panel = "completed", None, None
                _preview = False
            # V082：这张卡要是「被上游边界收过尾、但回合还没结束」的那一张，终稿就写回去。
            # 审批边界之后上游把 native 流降级成「got_done 时一次 send()」，不落回原卡
            # 就会多出一张卡 + 同一批工具步骤在新卡上再画一遍（2026-10-04 真机截图）。
            if turn_card and not _preview:
                _rec = self._ld_boundary_card_target(chat_id)
                if isinstance(_rec, dict):
                    _reused = await self._ld_reuse_boundary_card(
                        chat_id, content, status=turn_status, panel=turn_panel,
                        footer=turn_footer, rec=_rec)
                    if _reused is not None:
                        return _reused
            card = self._ld_render_card(
                chat_id, content, streaming=guarded, status=turn_status,
                panel=turn_panel, footer=turn_footer, turn_card=turn_card,
                status_locked=_preview)
            result = await self._ld_send_card(chat_id, card, reply_to=reply_to, metadata=metadata)
            if result is not None and getattr(result, "success", False):
                message_id = getattr(result, "message_id", "") or ""
                self._ld_track(message_id, chat_id, turn_card=turn_card)
                self._ld_note_text(message_id, content)
                if turn_card and not _preview:
                    self._ld_hb_note_final(chat_id)   # V075：非预览终稿也进安静窗口
                # P5 留痕：**正常**卡片出站已经在 `_ld_send_card()` 里记过一笔（同 kind 同 chat
                # ⇒ 限流键相同，这里必然被吃掉 —— ledger 里 `P5-出站留痕…` 那条变异「撤掉后
                # 四门禁全绿」就是这么来的，已按等价改动搬进对照表）。这行只为一种形态保留：
                # `success` 为真但**没拿到 message_id** —— 那种「脚本说成功、用户其实什么都
                # 没看到」的情况上面那条不记（它的判据是「真的发出去了」），只有这里能留下
                # 可 grep 的证据（`mid=` 为空即命中）。
                _log_outbound("card", chat_id, content, message_id)
                if guarded:
                    self._ld_clear_seed_failure(str(chat_id or ""))
                return result
            _context.note_plaintext_fallback("send 未成功")
            logger.warning("[larkdeck] 卡片发送未成功（%s），回落纯文本",
                           getattr(result, "error", "unknown"))
        except Exception as exc:  # 卡片是增强，绝不能因为卡片把消息弄丢
            _context.note_plaintext_fallback(f"send 异常：{type(exc).__name__}")
            logger.warning("[larkdeck] 卡片发送异常，回落纯文本: %s", exc, exc_info=True)
        _log_outbound("text", chat_id, locals().get("content", ""))
        plain = await fallback()
        if locals().get("turn_card") and not locals().get("_preview", False):
            self._ld_hb_note_final(chat_id)   # V075：卡片失败回落纯文本也是终态
        return plain

    # ------------------------------------------------------------ edit_message
    async def edit_message(self, chat_id: str, message_id: str, content: str, *,
                           finalize: bool = False):
        """流式更新：改写我们自己发出的卡片；别人的消息交回内置实现。

        R6a 审计中-3：卫生**只加在 `finalize=True`（收尾整卡）这一侧** ——
        `finalize=False` 的每一次编辑写的是**流式累积帧的中间态**，它的文本必须与上游
        发出来的字节一致（前缀链纪律，见 `_ld_stream_frame`），改一个字符就会让用户看到
        回答被重发一遍。判据是「这份文本是不是完整文本」，不是「这是哪条调用路径」。
        """
        _ld_visual_engine()
        _ld_card_status_header_enabled()
        _ld_show_reasoning()
        # V075 防御：新设计下上游永远拿不到心跳 mid，正常不会走到这里；若旧缓存/异常路径
        # 把 `⏳ Working — …` 当普通 edit 发来，且目标卡已不在我们的追踪表里（finalize 已清），
        # 一律成功 no-op，绝不回落 `super().edit_message()` 覆盖终稿。仍在追踪的卡
        # （真实流式正文恰好以该前缀开头）按原逻辑处理，不能误吞。
        if not finalize:
            _hb_text = str(content or "").lstrip().replace("\ufe0f", "")
            if (_cfg("cards") and getattr(self, "_client", None)
                    and _hb_text.startswith(_LD_WORKING_PREFIX)
                    and self._ld_known(message_id) is None
                    and self._ld_stream_for_message(message_id) is None):
                return self._ld_hb_result()
        state = self._ld_known(message_id)
        stream_state = (self._ld_stream_for_message(message_id)
                        if self._ld_body_source() == "own" else None)
        if not getattr(self, "_client", None):
            return await super().edit_message(chat_id, message_id, content, finalize=finalize)
        if state is None and stream_state is None:
            result = await super().edit_message(chat_id, message_id, content, finalize=finalize)
            if finalize:
                self._ld_hb_note_final(chat_id)   # V075：未知卡的终态 edit 也进安静窗口
            return result
        if state is None:
            # 极端路径（追踪表被淘汰等）：卡片仍在我们自己的活跃 native 流上，
            # **绝不能**把可能含合成进度的 `content` 交给 super()。用流里的 t0
            # 造一个最小追踪视图，正文选择仍走 own 规则。
            state = {"chat_id": chat_id, "t0": stream_state.get("t0"), "last": 0.0}
        # A 路审计（2026-09-23 高）：上游长任务心跳会对**同一条**投递消息先 `send()`
        # （带 `_interim_send=True`，被我们标成 `turn_card=False`）再反复 `edit_message()`。
        # 编辑必须沿用这张卡的回合属性，否则静默卡会被重新挂上面板/页脚/状态词。
        turn_card = bool(state.get("turn_card", True)) if isinstance(state, dict) else True
        try:
            if self._ld_body_source() == "own" and stream_state is not None:
                if int(stream_state.get("answer_gen") or 0) == 0:
                    try:
                        _gen = _panel.answer_generation(chat_id, require_binding=True)
                    except Exception:  # pragma: no cover - 防御性
                        _gen = 0
                    if _gen > 0:
                        _key = self._ld_stream_key_for_message(message_id)
                        if _key:
                            stream_state = {**stream_state, "answer_gen": _gen}
                            self._ld_stream_put(_key, stream_state)
                own = self._ld_stream_own_text(chat_id, stream_state)
                if finalize:
                    # core 权威终稿非空则整段采用；否则 own。
                    content = self._ld_final_body(content, own)
                else:
                    # F4 / 原生回落：interim core 文本可能含合成进度，own 模式一律不读它。
                    content = own
            if finalize:
                content = _sanitize_for_send(content)
            # ⚠️ 用 `_ld_frame_footer`（审计 C1）：这一帧**手上就有** message_id/chat/t0，
            #    页脚的值必须是**当下**的这一份（退回进程级快照会让页脚串台）。
            # Design D：状态在**这里**解析一次并同时给 render 与 frame_footer ——
            # on_session_end 与帧各自排队，收尾那一刻快照可能还没写 ok；非收尾锁 processing，
            # 不许把上一回合的 completed 读回来（A3-1/A3-2/B3-2）。
            # 非收尾**不许**读快照（上一回合 completed 会漏进预览）；只有收尾才用
            # 快照状态并缺省 completed（A3-2/B3-2）。
            if turn_card:
                # V084：收尾走唯一判据（`segment_final=True`）；非收尾保持旧口径 processing
                # （非 native 无流状态可判存活 ⇒ 不读快照，免得上一回合 completed 漏进预览）。
                turn_status = (self._ld_live_status(
                    chat_id=chat_id, message_id=message_id, segment_final=True)
                    or "completed") if finalize else "processing"
                card = self._ld_render_card(
                    chat_id, content, streaming=not finalize,
                    status=turn_status,
                    panel=self._ld_panel(chat_id, report_empty=bool(finalize)),
                    footer=self._ld_frame_footer({"message_id": message_id,
                                                  "chat_id": state.get("chat_id") or chat_id,
                                                  "t0": state.get("t0"),
                                                  "status": turn_status},
                                                 turn_card=True),
                    started=state.get("t0"), message_id=message_id,
                    turn_card=True,
                    status_locked=not finalize,
                )
            else:
                # 非回合卡：沿用 `send()` 的静默形态（面板/状态头/页脚全关），
                # 否则心跳编辑会把「Gateway online」这类提示重新装饰成回合卡。
                card = self._ld_render_card(
                    chat_id, content, streaming=False,
                    status="completed", panel=None, footer=None,
                    started=state.get("t0"), message_id=message_id,
                    turn_card=False, status_locked=True,
                )
            result = await self._ld_update_card(chat_id, message_id, card)
            if result is not None and getattr(result, "success", False):
                self._ld_note_text(message_id, content)
                _log_outbound("edit", chat_id, content, message_id)
                if finalize:
                    self._ld_forget(message_id)
                    if turn_card:
                        self._ld_hb_note_final(chat_id)   # V075：终态安静窗口
                return result
            logger.warning("[larkdeck] 卡片更新未成功（%s），回落内置编辑",
                           getattr(result, "error", "unknown"))
        except Exception as exc:
            logger.warning("[larkdeck] 卡片更新异常，回落内置编辑: %s", exc, exc_info=True)
        _log_outbound("text", chat_id, content, message_id)
        result = await super().edit_message(chat_id, message_id, content, finalize=finalize)
        if finalize:
            self._ld_hb_note_final(chat_id)   # V075：回落内置 edit 成功也是终态
        return result

    # ------------------------------------------------- native 流式（官方契约）
    #: Hermes 官方 native streaming 协议（gateway/stream_consumer_transport.py 消费）：
    #: 启用后工具进度合入流式帧、工具边界不再另发消息 —— 一回合一张卡的正规路径。
    #: 任何一帧失败都会让核心自动禁用 native 并回落 send/edit（消息不会丢）。
    SUPPORTS_NATIVE_STREAMING = True

    def supports_native_streaming(self, chat_type: Optional[str] = None,
                                  metadata: Optional[Dict[str, Any]] = None) -> bool:
        """保守探测：配置关了卡片 / native / 没有 SDK 客户端时返回 False，核心走老路径。"""
        _ld_visual_engine()  # V0：公共探测入口也读一次，覆盖 native 关闭/早退路径
        return (bool(_cfg("cards")) and bool(_cfg("native_streaming"))
                and bool(getattr(self, "_client", None)))

    async def send_stream_frame(self, text: str, *, finalize: bool = False,
                                chat_id: Optional[str] = None,
                                reply_to: Optional[str] = None,
                                **kwargs: Any) -> bool:
        """官方流式帧：``text`` 是**累积全文**，整卡替换到同一张卡片。

        seed 帧（空文本）建卡；普通帧原地更新；finalize 收尾。返回 False 时
        核心自动禁用 native 并回落 send/edit —— 卡片失败绝不丢消息。
        """
        turn = str(kwargs.get("turn_id") or "")
        # V084 P2（C5）：**收尾之后同一回合又来帧** ⇒ 把暂存的原卡状态放回去，
        # 这一帧就写在原卡上、页脚按判据重算成进行中词（否则旧卡写了 ✅ 永不自纠）。
        resumed = self._ld_resume_finalized_stream(str(chat_id or ""), turn)
        try:
            ok = await self._ld_stream_frame(
                text, finalize=finalize, chat_id=chat_id, reply_to=reply_to,
                turn_id=turn,
            )
        except Exception as exc:
            # 不能只打异常日志就 return False：核心同样会因为 False 停用本回合的 native，
            # 而「native 被停用 → 输出回落 send/edit（可能变成多条纯文本）」这条最强诊断
            # 会缺失。走 `_ld_stream_fail` 让「为什么掉 native」始终留痕（限流 30s 一条）。
            logger.warning("[larkdeck] native 流式帧异常，交由核心回落", exc_info=True)
            if resumed:
                self._ld_unresume_finalized(chat_id, turn)
            self._ld_remember_failed_frame(chat_id, turn, text)
            return self._ld_stream_fail(f"帧处理异常：{exc}")
        if not ok and not finalize:
            # v0.7.0 P1：记下失败帧文本（own 模式 F4 识别用），并打开“native 回落窗口”。
            # 任何 non-finalize 帧失败（不只空 seed）都会让 core 可能 `_first_send(合成文本)`；
            # own 模式 send() 必须在这个短窗口内拒绝 core 合成进度/密钥当正文。
            if resumed:
                self._ld_unresume_finalized(chat_id, turn)
            self._ld_remember_failed_frame(chat_id, turn, text)
            self._ld_note_seed_failure(str(chat_id or ""), turn)
        elif ok and not finalize:
            self._ld_clear_seed_failure(str(chat_id or ""))
        return ok

    def _ld_remember_failed_frame(self, chat_id: Optional[str], turn_id: str, text: str) -> None:
        """在 stream state 里记下最近一次失败帧原文（只用于识别 F4 重发）。"""
        chat = str(chat_id or "").strip()
        if not chat:
            return
        key = f"{chat}:{turn_id}" if turn_id else chat
        state = self._ld_stream_get(key)
        if state is None:
            return
        self._ld_stream_put(key, {**state, "last_failed_frame": str(text or "")})

    # ------------------------------------------------- CardKit 传输（阶段 9）
    @staticmethod
    def _ld_transport() -> str:
        """本回合的 native 帧走哪条传输。认不出的值按 ``patch`` 处理（不猜、不抛）。"""
        return "cardkit" if str(_cfg_raw("native_transport") or "").strip() == "cardkit" else "patch"

    @staticmethod
    def _ld_ck_requests() -> Any:
        """懒取 CardKit 的请求构造（Hermes 环境里才有 ``lark_oapi``）。

        **取不到就返回 None** ⇒ 调用方 fail-open 回落（单测环境正是这种情况：`test_units.py`
        是零 Hermes 依赖的，所以这里绝不能把 SDK 变成模块级 import —— 那会让单测直接崩）。

        ⚠️ **结果缓存**（含 `None` 的负面结果）：见 `_LD_CK_REQUESTS_CACHE` 的注释 ——
        这个方法每帧都被调用，而 `lark_oapi` 的子模块惰性加载让每次调用都上千次 import。
        """
        global _LD_CK_REQUESTS_CACHE
        if _LD_CK_REQUESTS_CACHE is not _LD_CK_REQUESTS_UNSET:
            return _LD_CK_REQUESTS_CACHE
        try:
            from lark_oapi.api.cardkit.v1 import (CreateCardRequest, CreateCardRequestBody,
                                                  ContentCardElementRequest,
                                                  ContentCardElementRequestBody,
                                                  BatchUpdateCardRequest,
                                                  BatchUpdateCardRequestBody)
            from lark_oapi.api.im.v1 import (CreateMessageRequest, CreateMessageRequestBody,
                                              ReplyMessageRequest, ReplyMessageRequestBody)
        except Exception:
            # ⚠️ **负面结果不缓存**（2026-09-22 实测踩到）：单测环境里 SDK 可能被临时打桩/遮蔽，
            # 「这一次拿不到」不等于「这个进程永远拿不到」——缓存 None 会让后续所有帧静默落回
            # patch 车道（表现：预览/settings 一次都不写，而代码看起来只是「优化」）。
            return None
        # ⚠️ **会话预览的两个模型必须单独 import**（R7 审计的留白第 5 条）：它们与上面那几个
        # 同属 CardKit 命名空间，但**能力等级完全不同** —— 缺了它们只该「关掉预览」，
        # 而混在同一个 try 里会让**整条 CardKit 传输**（建实体 + 元素写 + batch）一起被关掉、
        # fail-open 回 patch：用户失去打字机，而他根本没开过预览。
        # 缺了就在 `settings_card` 上抛一个说得清的错误 ⇒ 被 `_ld_ck_maybe_summary` 的
        # try/except 接住、只标死预览（这正是 H-1 那条修复的顺带收益）。
        try:
            from lark_oapi.api.cardkit.v1 import (SettingsCardRequest,
                                                  SettingsCardRequestBody)
        except Exception:
            SettingsCardRequest = SettingsCardRequestBody = None       # type: ignore[assignment]

        def _entity_payload(card_id: str) -> str:
            return json.dumps({"type": "card", "data": {"card_id": card_id}}, ensure_ascii=False)

        def _settings_card(card_id: str, payload: str, sequence: int,
                           uuid_value: str) -> Any:
            """`card.settings` 请求；老 SDK 缺这两个模型时**抛一个说得清的错误**。

            为什么抛而不是返回 None：调用方（`_ld_ck_settings`）的契约是「拿到响应对象」，
            返回 None 会让 `_ld_response_code(None)` 得到 0 —— 也就是**假成功**（预览静默不更新，
            还没有任何日志）。抛出去会被 `_ld_ck_maybe_summary` 的 try/except 接住 ⇒ 只标死预览、
            留下真实原因，整条 CardKit 传输不受影响。
            """
            if SettingsCardRequest is None or SettingsCardRequestBody is None:
                raise RuntimeError("这个版本的 lark_oapi 没有 SettingsCardRequest"
                                   "（会话预览不可用，其它 CardKit 能力不受影响）")
            return SettingsCardRequest.builder().card_id(card_id).request_body(
                SettingsCardRequestBody.builder().settings(payload)
                .sequence(sequence).uuid(uuid_value).build()).build()

        # ⚠️ `uuid` 是**请求去重键**（官方发送路径一直在填）：我们这条路径的写调用会退避重试，
        # 没有它的话「响应丢了但其实发成功了」会重发一次 ⇒ DM 里多一张实体卡，
        # 而那张卡永远收不到元素写入、也没人收尾（永久停在「⏳ 正在生成…」）。
        # 它的值必须由内容确定（同一次发送重试时不变），所以用 `ld-msg-<card_id>`。
        result = SimpleNamespace(
            create_card=lambda card_json: CreateCardRequest.builder().request_body(
                CreateCardRequestBody.builder().type("card_json").data(card_json).build()
            ).build(),
            send_entity=lambda receive_id, card_id: CreateMessageRequest.builder()
            .receive_id_type("chat_id").request_body(
                CreateMessageRequestBody.builder().receive_id(receive_id)
                .msg_type("interactive").uuid(f"ld-msg-{card_id}")
                .content(_entity_payload(card_id)).build()).build(),
            # 有回复锚点时走**回复**接口 —— 与 patch 传输同形（那边交给官方 `_send_raw_message`，
            # 它在没有 thread 元数据时也是 `reply_in_thread=False`）。丢了锚点 = 回答不再挂在
            # 提问下面；话题群里更糟，可能自成一条新话题（第十二路审计实测到锚点被整个丢掉）。
            reply_entity=lambda reply_to, card_id: ReplyMessageRequest.builder()
            .message_id(reply_to).request_body(
                ReplyMessageRequestBody.builder().msg_type("interactive")
                .reply_in_thread(False).uuid(f"ld-msg-{card_id}")
                .content(_entity_payload(card_id)).build()).build(),
            batch_update=lambda card_id, actions, sequence, uuid_value:
            BatchUpdateCardRequest.builder().card_id(card_id).request_body(
                BatchUpdateCardRequestBody.builder()
                .actions(json.dumps(actions, ensure_ascii=False))
                .sequence(sequence).uuid(uuid_value).build()).build(),
            # `card.settings`：改**卡级 config**（R7 用它更新会话列表预览）。
            # ⚠️ 老 SDK 没有这两个模型时**只关预览**（抛错 → 被上层 try/except 接住 → 只标死），
            # 绝不让它把整条 CardKit 传输拖下去 —— 见上面那段拆分的理由。
            # ⚠️ `summary` 必须是 **i18n 对象** `{"content": …}`：传裸字符串会被拒 `300122`（真机实测）。
            settings_card=_settings_card,
            write_element=lambda card_id, element_id, content, sequence, uuid_value:
            ContentCardElementRequest.builder().card_id(card_id).element_id(element_id)
            .request_body(ContentCardElementRequestBody.builder().content(content)
                          .sequence(sequence).uuid(uuid_value).build()).build(),
        )
        # 构造一次就够（上面那一大坨 lambda/Request builder 每帧重建没有任何意义）。
        _LD_CK_REQUESTS_CACHE = result
        return result

    async def _ld_ck_create(self, chat: str, *, answer: str, panel_text: str,
                            panel_tools_text: str,
                            reply_to: Optional[str] = None,
                            structured_view: Optional["_cardview.CardView"] = None) -> Any:
        """建 CardKit 实体 + 发实体卡。返回 ``(result, card_id, card_json)`` 或 ``None``。

        ⚠️ 第三个返回值是**建出来的那张卡的 JSON**：回合状态的元素表要从它里面抽
        （`_ck_elems_from_card`）—— 那是「结构」的唯一来源，不能靠再读一遍配置去猜。

        走的是官方三个接口（真机实测每一步都 ``code=0``，见 `docs/internal/plans/plan-6-effects.md` 阶段 9）：
        ``cardkit.v1.card.create`` → ``im.v1.message.create``（content 是
        ``{"type":"card","data":{"card_id":…}}``）。

        ⚠️ **页脚元素「要不要」的判据在函数体内的那一行（按配置），不是调用方传进来的** ——
        这里曾经有一个 `footer_text` 形参，而它**从来没被读过**（形参被函数体里那行写死的表达式
        盖掉了）。2026-09-16 审计实测：那是「同一件事两处真相」的静默形态 —— 调用方以为自己在
        决定页脚元素的有无，其实一个字节都没影响。形参与它唯一的生产者
        `_ld_seed_footer_text()` 都已删除，判据只剩这一处。
        """
        _ld_card_status_header_enabled()  # V0：cardkit 建实体入口也读一次
        reqs = self._ld_ck_requests()
        if reqs is None:
            return None                      # 没有 SDK ⇒ fail-open 回落（不猜、不抛）
        if structured_view is not None:
            # V1：结构化元素树（canary）。结构在 entity_skeleton 里一次定死。
            card = _cardview.entity_skeleton(structured_view)
            # V4.5：`streaming_print_ms` 在这条车道上也要生效（审计 B 中-4：结构化元素树里
            # 一直没有这个表达式，等于用户在结构化下把这个开关设了也白设）。
            _ms = _print_frequency_ms()
            if isinstance(_ms, int) and _ms > 0:
                card["config"]["streaming_config"] = _cards.streaming_config(_ms)
        else:
            card = _cards.cardkit_entity_card(answer, panel_text, streaming=True,
                                             expanded=bool(_cfg("panel_expanded")),
                                             panel=bool(_cfg("unified_panel")),
                                             # R3 收窄版：工具块是面板里的第二个元素（建实体时定死）
                                             panel_tools_text=panel_tools_text,
                                             # `footer: false` ⇒ 传 None ⇒ 页脚元素**不进卡**；
                                             # 开着但这一刻还没数据 ⇒ 空串 ⇒ 元素留在卡里等后续帧更新。
                                             # ⚠️ **判据是「要不要这个元素」（配置），不是「这一刻有没有
                                             # 数据」** —— 这里必须是**写死的表达式**，不能是
                                             # `self._ld_footer()`：那个函数在本进程第一次 API 调用之前
                                             # 返回 `None`（页脚指标来自官方钩子），而
                                             # `cardkit_entity_card` 的纪律是 `None ⇒ 元素不进卡`，
                                             # 元素表在建实体时定死 ⇒ 那一回合**永远没有页脚、也永远
                                             # 没有短码**（v0.7.2 起页脚本来就没有短码）。
                                             # 变异 `G2-9` 钉这一行（建实体时页脚元素必须建出来）。
                                             footer_text=("" if _cfg("footer") else None))
        # P1b：设备字号档位（建实体时定死 text_size；之后只写内容，不做结构性 patch）。
        card = _cards.apply_text_profile(card, _cfg_raw("text_profile"))
        # ⚠️ **基线闸门（两道墙）**：patch 路径超预算会分级丢装饰（面板→页脚→裸卡），而 cardkit
        # 的结构**在建实体时定死、之后不能改**，超了就是「整卡被飞书拒（230099 / 300305）⇒
        # 这一帧什么都没了」。所以这里守**实测硬上限**，超了就 fail-open 交给核心回落。
        wall = _ck_create_wall(card)
        if wall == "字节":
            _log_ck_over_budget_once(_cards.card_bytes(card))
            return None
        if wall == "元素":
            _log_ck_elements_over_once(_cards.count_elements(card))
            return None
        made = await self._ld_write_with_retry(
            lambda: reqs.create_card(json.dumps(card, ensure_ascii=False)),
            self._client.cardkit.v1.card.create, "建实体")
        card_id = getattr(getattr(made, "data", None), "card_id", None)
        if _ld_response_code(made) != 0 or not card_id:
            # R11-B2：**按内层码留痕**。这里以前是**静默** `return None`，帧路径只会说一句
            # 「CardKit 建实体/发实体卡失败」⇒ 「容量到顶（服务端 300305，因为本地闸门是
            # **本地**递归计数、可能与服务端口径漂移）」和「我们发了一份非法卡 JSON」在日志里
            # 长得一模一样。两种都是**确定性失败**（`_WRITE_RETRY_CODES` 里没有它们），
            # 但排查方向完全相反，所以必须点名。
            _log_ck_reject_once(
                _CkResult(False, _ld_response_code(made),
                          str(getattr(made, "msg", "") or "")), "建实体")
            return None
        anchor = str(reply_to or "").strip()
        if anchor:
            sent = await self._ld_write_with_retry(
                lambda: reqs.reply_entity(anchor, card_id),
                self._client.im.v1.message.reply, "回复实体卡")
        else:
            sent = await self._ld_write_with_retry(
                lambda: reqs.send_entity(chat, card_id),
                self._client.im.v1.message.create, "发实体卡")
        result = self._finalize_send_result(sent, "larkdeck cardkit send failed")
        if not getattr(result, "success", False):
            return None
        return result, str(card_id), card

    async def _ld_ck_write(self, card_id: str, element_id: str, content: str,
                           sequence: int) -> "_CkResult":
        """往实体卡的某个元素里写文本（**这是打字机的写入通道**）。

        ⚠️ 序号必须**单调递增**：用 ``settings`` 重开会话后序号没对齐会拿到
        ``300317``（真机实测）。这里由调用方在 stream state 里维护一个计数器。

        ⚠️ ``uuid`` 由 (卡, 元素, 序号) **确定性**推出 ⇒ 限流重试是**幂等**的：
        同一个 uuid 再发一次，服务端认得出是同一次写入（`write_element` 的第五个参数）。
        """
        reqs = self._ld_ck_requests()
        if reqs is None:
            # 没有 SDK ⇒ **不是**「卡死了」，是这一帧没法写：码给 0 会让调用方以为成功，
            # 所以这里合成一个「失败但无码」的结果（`code=0` 与 `ok=False` 的组合只有这一处）。
            return _CkResult(False, 0, "没有 CardKit SDK")
        resp = await self._ld_write_with_retry(
            lambda: reqs.write_element(card_id, element_id, content, int(sequence),
                                       f"ld-{card_id}-{element_id}-{sequence}"),
            self._client.cardkit.v1.card_element.content,
            f"写元素 {element_id}")
        return _CkResult(_ld_response_code(resp) == 0, _ld_response_code(resp),
                         str(getattr(resp, "msg", "") or ""))

    async def _ld_ck_settings(self, card_id: str, summary: Dict[str, Any],
                              seq: int, *, retry: bool = True,
                              state_ref: Optional[Dict[str, Any]] = None) -> "_CkResult":
        """写**卡级 config** 的 `summary`（R7 的「进展」：会话列表里那行预览文字）。

        真机实测的两条硬约束（`probe_ck_stream_ops.py --p3`）：
          * `summary` 必须是 **i18n 对象** `{"content": …}` —— 传裸字符串会得 `300122`；
          * `card.settings` **吃一个序号**，与元素写入**共用**同一个计数器。
        所以调用方必须把 `seq + 1` 写回状态；本函数本身不碰状态（与 `_ld_ck_batch` 同形）。
        """
        reqs = self._ld_ck_requests()
        if reqs is None:
            return _CkResult(False, 0, "没有 CardKit SDK")
        payload = json.dumps({"config": {"summary": summary}}, ensure_ascii=False)
        def make_request() -> Any:
            return reqs.settings_card(card_id, payload, int(seq), f"ld-{card_id}-s{seq}")

        if retry:
            resp = await self._ld_write_with_retry(
                make_request, self._client.cardkit.v1.card.settings, "会话预览")
        else:
            # ⚠️ `retry=False` 是**预览专用**（R7 审计低-7）：这次写排在**正文写之后**（提交点
            # 之后），撞限流时退避重试只会给这一帧白加最多 ≈1.0s（0.1+0.3+0.6），而失败已经
            # 只标死 ⇒ 重试的收益是**零**。元素写入与建实体照旧带重试：那些失败会让整帧失败。
            resp = await self._run_blocking(self._client.cardkit.v1.card.settings, make_request())
        # 预览也是**元素通道的逻辑写**（`card.settings` 吃一个序号、算一次配额）⇒ 记进滑窗，
        # 否则滑窗会比真实写入率少 ≈0.2 次/秒（附录 B 的 8.2 就是这么算出来的，R11-B1）。
        # ⚠️ 拿不到回合状态时**干脆不记**（而不是记到一个临时容器里）：守卫宁可少算一次，
        # 也不给自己虚报配额 —— 记到假容器里等于把「这一秒还欠多少」变成一句谎话。
        # ⚠️ `retry=True` 那一支今天**没有生产调用方**（`_ld_ck_maybe_summary` 恒用 `retry=False`，
        # B1 审计低-5 实测）：留着它是这个通用写入口的对称面，但别以为它会被走到 ——
        # 真要启用得同时决定「重试的那几次怎么记账」。
        if isinstance(state_ref, dict):
            _ck_window_note(state_ref, time.monotonic())
        return _CkResult(_ld_response_code(resp) == 0, _ld_response_code(resp),
                         str(getattr(resp, "msg", "") or ""))

    @staticmethod
    def _ld_ck_elems(state: Dict[str, Any]) -> List[str]:
        """这张实体卡**实际有哪些元素**（建实体时的决定，之后只读）。

        ⚠️ 这里**故意不做**「老状态兼容」：`ck_elems` 之前用的是 `ck_panel` 布尔，而
        `self._ld_streams` 是**纯进程内**状态 —— 换了代码就必须重启网关（否则跑的是旧模块），
        所以「老状态的回合」在新代码里根本不可能存在。留一个没人测的兼容分支比删掉它更危险
        （R1 审计的 D9：把兼容分支改坏，四门禁全绿）。真拿到坏状态就返回空表，
        由 `_ld_ck_apply` 把「空 ops」当契约违反处理（帧失败 + 留痕），而不是静默冻卡。
        """
        elems = state.get("ck_elems")
        if isinstance(elems, (list, tuple)):
            return [str(e) for e in elems]
        return []

    async def _ld_ck_batch(self, card_id: str, ops: Sequence["_CkOp"],
                           seq: int) -> "_CkResult":
        """一次 `card.batch_update` 写多个装饰元素（每帧最多这一次 + 正文一次）。

        真机实测（R0）：流式期间可用、**不关会话**、只占**一个** sequence。
        """
        reqs = self._ld_ck_requests()
        if reqs is None:
            return _CkResult(False, 0, "没有 CardKit SDK")
        actions = [{"action": "partial_update_element",
                    "params": {"element_id": op.element_id,
                               # ⚠️ `tag`/`text_size` 这类**结构性**字段不能进 partial update
                               # （飞书只允许改内容），所以只传 content。
                               "partial_element": {"content": op.content}}}
                   for op in ops]
        resp = await self._ld_write_with_retry(
            lambda: reqs.batch_update(card_id, actions, int(seq), f"ld-{card_id}-b{seq}"),
            self._client.cardkit.v1.card.batch_update, "装饰元素")
        return _CkResult(_ld_response_code(resp) == 0, _ld_response_code(resp),
                         str(getattr(resp, "msg", "") or ""))

    @staticmethod
    def _ld_ck_mark_dead(state_ref: Dict[str, Any], ops: Sequence["_CkOp"]) -> None:
        """把写失败的**装饰**元素标死：本回合后续帧不再写它们（省配额、也不再刷日志）。

        只标装饰：正文失败是整帧失败（fail-open 交核心），没有「下帧再试」这回事。

        ⚠️ 粒度是**整批**，不是「只标真的坏了的那个」（R2 审计第 3 条指出与附录 A 的措辞不一致）：
        `batch_update` 的**返回码是卡级的**，一批里哪个 action 失败从返回码上看不出来，所以
        唯一能诚实做的处置就是「这一批全标死」。代价被两件事兜住：① 冻结**只限本回合**
        （收尾帧走整卡 patch，面板/页脚/状态色一次补齐）；② 这条路本来几乎不会撞上
        （真机 50 次/秒连打零失败）。附录 A 的措辞已按这条改准。
        """
        if not isinstance(state_ref, dict):
            return
        dead = state_ref.get("ck_dead")
        if not isinstance(dead, set):
            dead = set()
        dead.update(op.element_id for op in ops)
        state_ref["ck_dead"] = dead

    async def _ld_ck_apply(self, card_id: str, ops: Sequence["_CkOp"], seq: int,
                           state_ref: Dict[str, Any]) -> Tuple[bool, int, Optional["_CkOp"]]:
        """按顺序写一批元素；返回 ``(是否全部成功, 用掉之后的序号, 失败的那个 op)``。

        ⚠️ **序号只增不减**：调用方必须把返回的序号**无条件写回状态**，哪怕中途失败 ——
        回退序号会让下一帧用同一个号，而 `uuid` 是由 (卡, 元素, 序号) 推出来的 ⇒ 服务端按
        去重键处理（**可能返回 0 但内容没变** = 静默半更新）。这条规矩来自第十二路审计。

        ⚠️ **「只增不减」到底测到了什么**（R2 审计指出旧注释把三种形状混成了一句，这里按实测重写）：
          * **撞号**（同一个号发两次）⇒ 实测 `300317`；
          * **回退 / 大跳之后没对齐**（`card.settings(seq=100)` 之后发 `content(seq=2)`）⇒ 实测 `300317`；
          * **前向空洞**（例如 5 之后直接发 7）**没有单独实测过** —— 旧注释那句「跳号也回 300317」
            说的是上面第二条，别当成「必须有连续」来引用。
        我们的实现里**不会出现空洞**：装饰与正文共用一个 `+1` 计数器（真机 ledger 实测 1..6 连续、
        2/3/4/6 只是**正文那一列**的值）。测试里钉的是「严格递增 + 不撞号 + 不跳号」这个
        **实现性质**，它比服务端实测到的那条更强 —— 但这个更强是白拿的（我们本来就只 +1）。
        """
        decor, answer = _ck_split(ops)
        # **未变化不重写**（R2 规则）：装饰只在内容**真的变了**时才发那一次 batch。
        # 收益是写入预算的一半：一帧里真正会变的只有正文，面板/页脚往往好几帧不动
        # （面板等新工具/新推理数据，页脚等下一次 API 请求），稳态下每帧只写 1 次。
        # ⚠️ 判据是 state 里的 `ck_decor`（**已确认写成功**过的那份内容），不是「上一帧算出来的
        # 内容」—— 拿「算出来的」当已写会把「其实没写成功」的装饰永久静默冻结（本项目的头号
        # 失败模式），所以记账只在 batch 返回成功后发生（见下面那行）。
        sent = state_ref.get("ck_decor")
        sent = sent if isinstance(sent, dict) else {}
        fresh = [op for op in decor if sent.get(op.element_id) != op.content]
        if fresh and not _ck_window_allow(state_ref, time.monotonic()):
            # ── **滑窗写入守卫**（R11-B1）：这一秒的配额已经用掉 10 次 ⇒ **让出这次装饰**。
            # 两条边界必须同时守住（各有一条变异钉住）：
            #   ① **不置 `ck_decor`** —— 记账只发生在 batch 真的写成功之后（下面那个 `else:`）。
            #      在这里记一笔就等于把「没写」说成「写了」，去重逻辑随后会**永久跳过**这些
            #      元素 = 装饰静默冻结（本项目最怕的失败形态：看得见、没日志、也不回落）。
            #   ② **跳过 ≠ 失败**：本帧照旧返回 `True`（下面那段不动）—— 装饰是增强，
            #      为它把整帧判失败会买下「核心停用本回合 native ⇒ 用户掉成纯文本」这条链。
            # ⚠️ **正文（提交点）永远不跳**：帧文本是累积全文，核心按「这一帧送达」乐观记账，
            # 跳过正文 = 用户永远看不到那一段（finalize 帧尤其致命）。所以这个守卫**不是**
            # 硬限速器，它只把**可重放**的装饰写让出来；正文与预览照发，极端情况下窗口仍可能
            # 被正文顶破 —— 那是有意的取舍（宁可多花一次配额，也不能让卡片停在半截）。
            state_ref["ck_window_skips"] = int(state_ref.get("ck_window_skips") or 0) + 1
            _log_ck_window_skip_once([op.element_id for op in fresh],
                                     len(_ck_window(state_ref)))
        elif fresh:
            # 装饰**一次 batch 发走**（写入预算：每帧 ≤2 次；R0 实测 batch 只占 1 个 sequence）
            seq += 1
            batch_res = await self._ld_ck_batch(card_id, fresh, seq)
            _ck_window_note(state_ref, time.monotonic())   # 真的发出去了（成功与否都占配额）
            if not batch_res.ok:
                # 装饰失败**不 fail-open**（处置矩阵：`DEAD` + 限流 WARNING，帧继续）：
                # 把装饰失败升级成整帧失败，会买下「上游补 finalize + `_first_send` ⇒ DM 两张卡」
                # 这条链；而静默吞掉又是本项目的头号失败模式 —— 唯一同时满足两边的形态是
                # 「不 fail-open 但必须留痕」。正文失败仍然 fail-open（没有正文这张卡就没意义）。
                #
                # ⚠️⚠️ **卡级死法在装饰这一路也要降级**（R5 审计的高-1，实测能绕过全部门禁）：
                # 旧代码只在**正文**写入失败时查 `_CARD_DEATH_CODES`。于是「批量写入先撞上
                # `300309`（会话已关）」这条形状会走 DEAD 分支：整批标死、帧照旧返回 True、
                # `ck_degrade` 永远不置位 ⇒ 后续每一帧都往一个**已经关掉的会话**写正文，
                # 卡片静默冻在流式态 —— 正是 R5 要治的病。所以这里先把降级决定记下来，
                # 由帧路径统一处理（帧路径会清 `card_id` 并改用整卡 patch 续写同一张卡）。
                if batch_res.code in _CARD_DEATH_DECOR_CODES:
                    state_ref["ck_degrade"] = batch_res.code
                # ⚠️ **标死范围尽量收窄**（R5，真机实测支撑）：批级返回码能反映坏 id，而且
                # **msg 会点名它**（`ErrMsg: not find elementID : <id>`，`--lanes` 实测
                # `code=300313`）⇒ 解析得出**且真的在这一批里**就只标那一个，其余装饰下一帧照常写。
                # ⚠️ 「解析得出」不够（R5 审计的中-4）：msg 形状不止一种，实测有两个反例 ——
                # ① 解析结果被截断（`ghost_missing_element` ⇒ `ghost_missing_elemen`）；
                # ② 误伤（`elementID : panel_body … (the offending field is footer)` 里点名的是
                #    上下文而不是真凶）。两种情况都会「标死一个好元素、放走坏元素」，且日志会撒谎。
                # 所以判据是**解析出的 id 必须命中这一批的 op**，否则一律退回整批标死（保守）。
                blamed = batch_res.bad_element_id()
                hit = [op for op in fresh if op.element_id == blamed] if blamed else []
                dead_ops = hit or list(fresh)
                self._ld_ck_mark_dead(state_ref, dead_ops)
                _log_ck_decor_write_failed_once(dead_ops, batch_res.code,
                                                blamed if hit else None)
            else:
                # 记账 = 「卡上现在是这个内容」。所以 ① 只记**这一次真的发出去的** op
                # ② **合并**历史：本帧只写面板（页脚没变）时，页脚的记录不能被本帧抹掉，
                # 否则下一帧会把没变的页脚再写一次（去重记账自己戳出一个洞）。
                # ⚠️ **记账必须在 `else:` 里（成功分支），不许挪到 batch 调用之前**：挪上去之后
                # 「装饰没写成功」会被记成「写成功了」，接着它就会被去重逻辑永久跳过 = 静默冻结。
                # 今天这个挪动**会被 `ck_dead` 掩蔽**（同一元素随即被标死），所以门禁一度抓不住它
                # （R2 审计实测：挪到前面 132/132 全绿）—— 现在由用例 ②b 直接断言
                # 「装饰失败那一帧**没有**任何 `ck_decor` 记账」把它钉住（变异 `R2-13`）。
                state_ref["ck_decor"] = {**sent,
                                         **{op.element_id: op.content for op in fresh}}
        if answer is None and not fresh:
            # **一帧里一个 op 都写不出去 ⇒ 契约违反**，不是「没什么可写」：元素表为空、表里全是
            # 卡里没有的 id、或者装饰全被判成「未变化」而计划里又没有正文 —— 这几种都意味着
            # 这张卡这一帧长不动，而返回成功会让核心以为一切正常：**卡片静默冻死、一行日志都
            # 没有、也不回落**（R1 审计的 U1）。所以按失败处理。
            # 这条检查**放在过滤之后**（覆盖上面所有形状），只此一处；`not ops` 与它等价 ——
            # 两处都写会让「撤掉这条修复」的单点变异打不中（实测：留着旧的那行，U1 变异全绿）。
            # 正文 op 是**故意不做去重**的：帧只在 `text` 变了时才走到这里，正文内容必然是新的；
            # 给它也加去重就等于把「这一帧到底写没写」变成猜测。
            return False, seq, None
        if answer is not None:
            seq += 1
            wrote = await self._ld_ck_write(card_id, answer.element_id, answer.content, seq)
            # 正文这一次逻辑写**永远不跳**（它是提交点，见上面守卫那段说明），但照旧记进滑窗：
            # 守卫要算的是「这一秒真的欠了飞书多少次写」，漏记正文等于给自己虚报余量。
            _ck_window_note(state_ref, time.monotonic())
            if not wrote.ok:
                # **卡级死法 ⇒ 转 patch 车道**（R5，处置矩阵的 `DEGRADE`）：这张实体卡的元素通道
                # 已经不可用（会话被关 / 序号冲突 / 元素没了），但消息本身还在 ⇒ 用 `message.patch`
                # 把**同一张卡**换成普通卡继续写（真机实测 patch 能覆盖实体卡消息）。
                # 只把决定记进 state，**真正的降级动作在帧路径上做**（那里才有 patch 的代码路径）：
                # 这里负责「不吞掉这个事实」。
                if wrote.code in _CARD_DEATH_CODES:
                    state_ref["ck_degrade"] = wrote.code
                # P1a：把服务端返回码**回填到失败 op** 上。调用方原先把它当 `_CkResult`
                # 调 `inner_code()` ⇒ AttributeError ⇒ 外层只留「帧处理异常」，具体元素
                # 与返回码一起丢。失败 op 仍是 `_CkOp`（角色/元素名不能丢），额外带 code。
                return False, seq, answer._replace(code=wrote.code)
        return True, seq, None

    async def _ld_ck_split(self, chat: str, text: str, state: Dict[str, Any],
                           offset: int, reply_to: Optional[str],
                           now: float) -> Optional[Dict[str, Any]]:
        """**封旧卡 + 开新卡**（R4）：成功返回新卡那一份回合状态，失败返回 None（调用方 fail-open）。

        为什么值得为它多花写入配额：不切卡的话，正文一超过单卡硬上限，这一帧就只能 fail-open
        ⇒ 核心停用本回合 native ⇒ 用户从「逐字卡片」掉成一条条纯文本（卡上还停在半截）。
        超长回答（约四万字以上）恰恰是最需要卡片的时候。

        ⚠️ **这一帧的写入次数故意超出「每帧 ≤2 次」的预算**（封卡 patch + 建实体 + 发实体卡 +
        元素写）：切卡是**低频事件**（几万字才一次），而那条预算规则是给「稳态每 0.25 秒一帧」
        定的 —— 宁可多花一次配额，也不要丢内容或掉回纯文本。这条例外写在这里，别当成预算被无视。
        """
        # ⚠️ 封卡预算**必须与帧路径的触发阈值同源**（`_CK_SPLIT_SEAL_AT`）：两处各算一次的话，
        # 阈值一改就会出现「触发了但切点说『整段都装得下』」这种自相矛盾（实测踩到过）。
        seal_budget = int(_CK_SPLIT_SEAL_AT)
        tail_budget = int(_cards.FEISHU_CARD_BYTE_LIMIT * _CK_SPLIT_TAIL_RATIO)
        cut = _ck_split_point(text, offset, seal_budget=seal_budget, tail_budget=tail_budget)
        if cut is None:
            return None
        old_message_id = str(state.get("message_id") or "")
        # ① 封旧卡：整卡 patch（那一刻流式本来就结束 —— 我们**绝不会**再往它写元素）
        sealed = text[offset:cut]
        if _ld_visual_engine() == "structured":
            # V084（B′ 路高-1）：封旧卡**不许写 ✅** —— 触发封卡的条件是正文超字节预算，
            # 而**同一回合还在新卡上继续跑**（B′ 实测：封旧卡 ✅、新卡 ✍️，同一回合两张卡
            # 自相矛盾）。封卡只该表示"这张卡不再更新"，不该表示"回合结束了"。
            # status 只进 `_ld_cardview` 的颜色/文案；`entity_skeleton` 的结构与
            # `streaming_mode` 不随它变 ⇒ 改状态词**不影响**"终态/折叠"语义。
            sealed_view = self._ld_cardview(
                chat, sealed + "\n\n" + _i18n.t("stream.continued"),
                status=self._ld_live_status(chat_id=chat, segment_final=False) or "processing",
                started=state.get("t0"), message_id=old_message_id)
            # ⚠️ 同上：封旧卡也保留面板（它带着这一张卡的中止/完成色）。
            card = _cards.apply_text_profile(_cardview.entity_skeleton(sealed_view),
                                             _cfg_raw("text_profile"))
        else:
            card = self._ld_build_card(sealed + "\n\n" + _i18n.t("stream.continued"),
                                       streaming=False,
                                       panel=self._ld_panel(chat, report_empty=True),
                                       # V084（B′ 路高-1）：同上 —— 非结构化车道封旧卡
                                       # 也不许写 ✅（回合还在新卡上继续）。
                                       footer=self._ld_frame_footer({
                                           "chat_id": chat, "t0": state.get("t0"),
                                           "status": self._ld_live_status(
                                               chat_id=chat, segment_final=False) or "processing"},
                                           default_status="processing"))
        result = await self._ld_update_card(chat, old_message_id, card)
        if result is None or not getattr(result, "success", False):
            logger.warning("[larkdeck] 卡链：封旧卡失败（%s），本帧回落",
                           getattr(result, "error", "unknown"))
            return None
        # 封掉的卡不再追踪：`/stop` 的重绘只针对**最新那张**（多卡同时变色列入后续阶段）。
        # 但它的 id 留在 `ck_cards` 里 —— 那是「这一回合发过哪几张卡」的唯一记录。
        self._ld_forget(old_message_id)
        # ② 开新卡：只写**剩下的那一段**（写整段会让用户把前半段再看一遍 —— R4 最大的观感坑）
        new_body, new_tools = self._ld_panel_parts(chat)
        structured = _ld_visual_engine() == "structured"
        if structured:
            new_view = self._ld_cardview(chat, text[cut:])
            # V075：切卡后 hb_title **不继承**（否则 Working 会印在续卡/终卡上，而清标题的
            # 判据只看正文变化、普通 split 帧清不掉）；下一拍上游心跳会重新合入新卡。
            # A1：封旧卡之后开的新卡同样是**运行中** ⇒ 与 seed 建卡同一条配置（旧卡在上一行
            # 按 `status="completed"` 建，保持终态语义 = 折叠，两者不能混用）。
            new_view.panel.expanded = bool(_cfg("streaming_panel_expanded"))
            made = await self._ld_ck_create(chat, answer=text[cut:],
                                            panel_text=new_body, panel_tools_text=new_tools,
                                            reply_to=reply_to, structured_view=new_view)
        else:
            made = await self._ld_ck_create(chat, answer=text[cut:],
                                            panel_text=new_body, panel_tools_text=new_tools,
                                            reply_to=reply_to)
        if made is None:
            logger.warning("[larkdeck] 卡链：开新卡失败，本帧回落")
            return None
        new_result, new_card_id, new_card_json = made
        new_message_id = getattr(new_result, "message_id", "") or ""
        if not new_message_id:
            logger.warning("[larkdeck] 卡链：新卡没拿到 message_id，本帧回落")
            return None
        self._ld_track(new_message_id, chat)
        logger.info("[larkdeck] 卡链：封 %s（%d 字）→ 新卡 %s（余 %d 字）",
                    old_message_id[-8:], len(sealed), new_message_id[-8:], len(text) - cut)
        _new_has_panel = _ck_has_panel_from_card(new_card_json)
        new_state = {
            **state,
            "message_id": new_message_id, "chat_id": chat, "t0": state.get("t0") or now,
            "last": text, "last_at": now, "frames": 0, "skipped": 0,
            "card_id": new_card_id, "ck_seq": 0,
            "ck_elems": _ck_elems_from_card(new_card_json),
            # V075：新卡重新扫 panel 存在性；不继承旧卡的元素级 missing/dead 标记。
            "ck_has_panel": _new_has_panel,
            "ck_panel_missing": not _new_has_panel,
            "ck_summary_at": now, "ck_summary": _cards.summary_text(text),
            # 新卡的正文从 cut 开始 ⇒ 之后每一帧都按 `text[ck_offset:]` 渲染
            "ck_offset": cut,
            "ck_cards": list(state.get("ck_cards") or []) + [old_message_id],
            "ck_sealed_bytes": int(state.get("ck_sealed_bytes") or 0) + _card_body_bytes(sealed),
            # 新卡不能继承旧卡的元素级死法/去重记账（R5/A3），也不能继承 Working 标题。
            "ck_dead": set(), "ck_decor": {}, "hb_title": "",
            # ⚠️ 元素级死法不能跨卡继承（审计 A/B）：旧卡 panel 判死，不代表新实体 panel 有问题。
            "ck_panel_dead": 0,
            # ⚠️ 同理：页脚元素级死法（V084 `ck_footer_missing`）**绝不能跨卡继承** ——
            # 新卡是全新实体、footer 元素刚刚建出来，继承标记会让新卡页脚永远不写
            # （用户看到的就是"和完整回复生成时差不多"的原抱怨）。
            "ck_footer_missing": False,
        }
        if structured:
            new_state["engine"] = "structured"
            # 新卡由 entity_skeleton(new_view) 一次建出来，里面的嵌套轮已按 finalized 给了
            # 初始展开态 ⇒ 这里把这批 id 直接记成「已发过」，后续帧只写内容、不再重放
            # expanded；稳定签名同样去 expanded，避免下一帧为了补一次省略而多发写。
            _new_partial, _new_sig, _new_rounds = _ck_panel_partial_for_state(new_view.panel)
            new_state["ck_panel_sig"] = _new_sig
            new_state.update(_new_rounds)
        return new_state

    async def _ld_ck_maybe_summary(self, card_id: str, display: str, state_ref: Dict[str, Any],
                                   seq: int, now: float) -> Tuple[int, Dict[str, Any]]:
        """按限频更新**会话列表预览**（R7 的后半），返回 ``(新的序号, 要并进状态的字段)``。

        为什么这件事值得单开一条路：飞书的会话列表显示的是卡片的 `config.summary` ——
        建卡时它是 `Hermes`（`cards.DEFAULT_TITLE` 兜底；⚠️ R7 审计的 L-1 更正：本注释以前写的
        「建卡时是 ⏳ 正在生成…」**是错的**，那是**正文**占位），收尾时是回答的开头。中间那
        几分钟里列表一直停在旧文字，而**核心在流式期间不会替我们更新它**（它只管正文）。

        纪律（每一条都有理由，别简化）：
          * **限频** `_CK_SUMMARY_INTERVAL`：`card.settings` 吃一个序号、算一次逻辑写
            ⇒ 绝不许每帧发（窗口内的帧一次都不写；预算换算见附录 B）；
          * **失败只标死**（`ck_summary_dead`）+ 限流 WARNING：它坏了不影响卡片内容，
            所以**绝不让这一帧失败**（fail-open 会让整回合掉成纯文本，代价与收益不成比例）。
            ⚠️ **「失败」包括抛异常**（R7 审计高-1，实测能绕开当时全部门禁）：官方
            `_run_blocking` 是 `loop.run_in_executor(...)`，而 SDK 的 `Transport.execute` 里
            `requests.request(...)` **一行 try 都没有** ⇒ 一次连接重置/超时就会把异常直穿到
            `send_stream_frame` 的 except ⇒ 这一帧返回 False ⇒ 核心**停用本回合 native**，
            用户从卡片掉成纯文本（卡已经在 DM 里了，于是还会多一条重复文本）。
          * **不重试**（`retry=False`，R7 审计低-7）：失败既然只标死，重试就只剩白等；
          * **序号共用**：成功才 `seq += 1` 并把新序号交回调用方写进状态 —— 跳号/撞号都会被
            服务端拒（`300317`）。**失败/异常时序号也已经消耗掉**（那次写真实发生了）⇒
            调用方要把返回的序号无条件落账（与 `_ld_ck_apply` 的「只增不减」同一条规矩）；
          * **内容没变就不发**：预览文字与上次一样时省掉这次写；
          * **处置等级**（R7 审计中-4）：预览是**独立一档** —— 一律 DEAD、不看码表、也不置
            `ck_degrade`。理由：`card.settings` 坏掉时元素通道通常也坏了，而**下一帧的元素写**
            会自己拿到 `300309` 并走 `DEGRADE`；在预览这一路再判一遍码表就是同一件事两处真相
            （附录 A 的表头已按这条改准）。
        """
        fields: Dict[str, Any] = {}
        if state_ref.get("ck_summary_dead"):
            return seq, fields
        interval = float(_CK_SUMMARY_INTERVAL)
        last_at = state_ref.get("ck_summary_at")
        if isinstance(last_at, (int, float)) and now - float(last_at) < interval:
            return seq, fields
        text = _cards.summary_text(display)
        if not text or text == state_ref.get("ck_summary"):
            return seq, fields
        seq += 1
        try:
            res = await self._ld_ck_settings(card_id, {"content": text}, seq, retry=False,
                                             state_ref=state_ref)
        except Exception as exc:
            # 见 docstring 里那条纪律：**异常与返回码同等对待**，都只标死、绝不影响这一帧。
            logger.debug("[larkdeck] 会话预览写入异常", exc_info=True)
            res = _CkResult(False, 0, str(exc))
        if res.ok:
            fields = {"ck_summary": text, "ck_summary_at": now}
        else:
            # 标死 + 留痕；**不改 `ck_summary_at`**（让状态如实反映「上次成功是什么时候」），
            # 但 `ck_summary_dead` 会让后续帧直接短路，不再白试（也就不会再刷日志）。
            fields = {"ck_summary_dead": True}
            _log_ck_summary_failed_once(res.code)
        return seq, fields

    async def _ld_write_with_retry(self, make_request: Any, call: Any, what: str) -> Any:
        """CardKit 写调用的**限流退避**（与 patch 路径的 `_ld_update_card` 同一层保护）。

        为什么必须有（第十二路审计）：`_ld_update_card` 早就有这层退避，而 CardKit 的
        元素写入 / 建实体 / 发实体卡**一次都不重试** —— 撞上一次限流，这一帧就返回 False，
        内核随即**停用本回合的 native**：用户后面看到的就不再是逐字卡片了。
        同一个错误码在两条传输上给出不同后果，是纯粹的不对称；而 `_TRANSIENT_CODES`
        的注释里明明写着那两个 CardKit 码是「预先收口」，等于承诺了一件没做的事。

        ⚠️ **只重试 `_WRITE_RETRY_CODES`**（频率限制类，服务端拒绝了这次请求 ⇒ 幂等安全）。
        `300309`/`300317` 是结构性状态，原样重发不可能成功，立刻把响应交回调用方判失败。
        ⚠️ 请求**每次都重建**（照抄 `_ld_update_card` 的写法）：SDK 的请求对象不保证可复用。

        ⚠️⚠️ **调用放大效应**（R2 审计实测，别再把它说成「每帧最多 2 次」）：退避表有
        `len(_TRANSIENT_BACKOFF)` 项 ⇒ **一次逻辑写 = 最多 `len+1` 次 HTTP 调用**。一帧有
        2 次逻辑写（装饰 batch + 正文 content）⇒ **限流风暴下单帧最坏 9 次调用、
        退避睡眠 2.0s（2 次可重试的 ×4 + 预览 1 次不重试），耗时最坏
        ≈2.0s**（退避 0.1+0.3+0.6 各来一遍）。所以 `_CK_WRITES_PER_FRAME` 是**逻辑写预算**，
        **不是**「每帧最多 2 次 API 调用」这句更强的话 —— 文档口径必须写清（审计第 1 条）。
        为什么仍然选「重试」而不是「早失败」：帧失败会让内核**停用本回合的 native**，
        用户后面看到的是纯文本（比等 2 秒更差）；而按实测，这条路本来几乎不会撞限流
        （真机连打 50 次/秒零失败）。
        """
        response: Any = None
        for attempt in range(len(_TRANSIENT_BACKOFF) + 1):
            response = await self._run_blocking(call, make_request())
            code = _ld_response_code(response)
            if code not in _WRITE_RETRY_CODES:
                return response
            if attempt < len(_TRANSIENT_BACKOFF):
                delay = _TRANSIENT_BACKOFF[attempt]
                logger.info("[larkdeck] CardKit %s 命中限流码 %s，%.1fs 后重试（第 %d 次）",
                            what, code, delay, attempt + 1)
                await asyncio.sleep(delay)
        return response

    @staticmethod
    def _ld_body_source() -> str:
        """当前正文来源：``legacy``（过渡默认）| ``own``（v0.7.0 目标路径）。"""
        raw = str(_cfg_raw("body_source") or "").strip().lower()
        return "own" if raw == "own" else "legacy"

    @staticmethod
    def _ld_final_body(core_text: str, own_text: str) -> str:
        """finalize 正文选择的**唯一判据**（v0.7.0）：

        * core 空 → own；
        * core 非空且以 own 为前缀（或二者相等）→ 整段 core（权威扩展 / 清理终稿）；
        * **core 是 own 的精确后缀** → 取 own 整段：core 是权威尾稿，own 前面的
          正文是本轮已经流式展示过的前段（工具调用前的正文），不能因 core 只含
          最后一段而静默消失；
        * 其余分叉 → 整段 core（投递权威）。
        绝不 split/rsplit 分隔符，绝不拼接；分叉/后缀关系只记日志。
        """
        core = str(core_text or "")
        own = str(own_text or "")
        if not core:
            return own
        if not own or core.startswith(own) or core == own:
            return core
        # core 是 own 的**精确后缀**：core 保留权威尾稿，own 前面还有本轮已经流式
        # 展示过的正文（例如工具调用前的“开始”）。此时取 own 整段，绝不裁切/拼接。
        if own.endswith(core):
            return own
        return core

    def _ld_own_text(self, chat: str) -> str:
        """严格绑定的 own 累积（无 ``chat->session`` 或绑定过期 → 空，绝不退回最近活跃）。"""
        try:
            own, _armed, _complete = _panel.answer_state(chat, require_binding=True)
            return str(own or "")
        except Exception:  # pragma: no cover - 防御性：状态层异常不得让帧失败
            logger.debug("[larkdeck] own 累积读取失败，按空正文处理", exc_info=True)
            return ""

    def _ld_log_finalize_divergence(self, core: str, own: str) -> None:
        """finalize 两份文本分叉时留证据；**只记录，不参与选正文**。"""
        if not core or not own or core == own:
            return
        limit = min(len(core), len(own))
        first = limit
        for index in range(limit):
            if core[index] != own[index]:
                first = index
                break
        _log_body_diag_once(
            "finalize-divergence",
            "[larkdeck] finalize 分叉：own_len=%d core_len=%d first=%d "
            "core_prefix_of_own=%s own_prefix_of_core=%s（整段选一，不切片不拼接）",
            len(own), len(core), first, core.startswith(own), own.startswith(core))

    def _ld_body_text(self, text: str, chat: str, *, finalize: bool,
                      stream_state: Optional[Dict[str, Any]] = None) -> str:
        """帧文本 → **要渲染的正文**（正文净化的唯一入口）。

        v0.7.0 P1 起按 ``body_source`` 分两条路：
          * ``own``：``finalize=False`` **完全不读** ``text``，只回严格绑定的 own 累积
            （空由展示层给占位）；``finalize=True`` 按 :meth:`_ld_final_body` 整段选一。
            传入 ``stream_state`` 时还会校验建卡时的 session/世代（防主帧路径串会话/回合）。
          * ``legacy``：保留旧的“按证据剥核心叠加进度块”路径，直到 P2b 归档后删除。
        """
        if self._ld_body_source() != "own":
            return self._ld_body_text_legacy(text, chat, finalize=finalize)
        own = (self._ld_stream_own_text(chat, stream_state)
               if stream_state is not None else self._ld_own_text(chat))
        if finalize:
            self._ld_log_finalize_divergence(str(text or ""), own)
            return self._ld_final_body(text, own)
        return own

    def _ld_body_text_legacy(self, text: str, chat: str, *, finalize: bool) -> str:
        """旧路径（P2b 删除）：按前缀证据剥掉核心叠加的工具进度块。

        三个决策点，都在这里：
          * ``progress_lines_in_body: true`` ⇒ **原样渲染**（用户明确要核心那套：正文区也滚工具行）；
          * ``finalize=True``（收尾帧）⇒ **原样渲染**（那一帧通常是纯累积正文，没有进度块可剥；
            多剥一次就是不可逆地吞正文）。⚠️ **例外**：帧失败后核心会拿**同一个合成文本**再发一帧
            ``finalize=True``（``stream_consumer_transport.py:391``）—— 那一帧确实带进度行，
            本条件会把它留在正文里（有意取舍与改法见 :func:`_strip_core_progress` 条件 0）；
          * 否则按证据剥掉核心叠加的工具进度块（证明不了就不剥，见 :func:`_strip_core_progress`）。

        ⚠️ ``finalize`` 是**必填关键字**（没有默认值）：默认值会让「新调用点忘了传」静默退回
        有缺陷的行为，而那正是收尾帧吞正文的入口。

        ⚠️ 这个配置项**早就存在**（`_DEFAULTS` + `plugin.yaml` + README 三处都有，默认 ``false``），
        但在 2026-09-14 之前它的唯一实现是 ``format_tool_event`` 返回 ``None`` —— 而那个扩展点
        在 Hermes 0.21.1 的**生产路径上根本没有调用点**（唯一调用者在
        ``gateway/stream_dispatch.py``，那个 dispatcher 只在测试里被构造）。
        于是「正文只有回答」这句文档**一直是空转的**，真机上工具行照样出现在卡片正文里。
        R11-A7 把它接到真正的帧文本上 ⇒ 同一句文档、同一个默认值，从此**真的成立**。

        为什么收敛成一个方法：任何第二处「顺手也剥一下」的调用点都会变成两处真相
        （本项目最怕的形态）—— 而且四门禁抓不住它，只有真机上「同一帧有的地方剥了、
        有的地方没剥」这种症状才会暴露。
        """
        if _cfg("progress_lines_in_body"):
            return text
        try:
            accumulated, tool_pending, complete = _panel.answer_state(chat)
        except Exception:  # pragma: no cover - 防御性：状态层异常绝不能让整帧失败
            logger.debug("[larkdeck] 正文净化取状态失败，按原样渲染", exc_info=True)
            return text
        try:
            # 必须与 `answer_state` 取**同一个会话**的工具桶：`snapshot(chat)` 走的是
            # 面板的「最近活跃/绑定」选择，可能与正文累积选中的会话不同（审计 A-P2）。
            # 归属不一致时拿别的会话的工具名单去剥本会话的正文，会把真实文本剥空。
            tools, running = _panel_tool_names(chat)
        except Exception:  # pragma: no cover - 同上：取不到工具名单就不做空累积剥离
            logger.debug("[larkdeck] 正文净化取工具名单失败，按原样渲染", exc_info=True)
            tools, running = [], []
        display = _strip_core_progress(text, accumulated, tool_pending, complete,
                                       finalize=finalize, tools=tools, running=running)
        if (display == text and not accumulated and tool_pending and complete
                and not finalize):
            # v0.6.1 diagnostic: the empty-accumulated progress frame was not
            # stripped (shape/tool-name mismatch). One bounded line so the next
            # real-device retry tells us exactly what core sent.
            _log_body_diag_once(
                "empty-accum-progress",
                "[larkdeck] 空累积工具帧未剥离：tools=%r frame=%r",
                tools[:8], text[:200])
        if (finalize and text.strip() and not accumulated and tool_pending
                and complete):
            # Final frames are never stripped; log when that means a tool block
            # could be the only visible content, so the next retry is decisive.
            _log_body_diag_once(
                "finalize-progress",
                "[larkdeck] 收尾帧含工具帧且无累积正文：tools=%r frame=%r",
                tools[:8], text[:200])
        return display

    def _ld_heartbeat_cancel(self, key: str) -> None:
        task = _LD_HEARTBEATS.pop(str(key), None)
        if task is not None and not task.done():
            task.cancel()

    def _ld_heartbeat_cancel_chat(self, chat: str) -> None:
        prefix = f"{str(chat)}:"
        for key in list(_LD_HEARTBEATS):
            if key == str(chat) or key.startswith(prefix):
                self._ld_heartbeat_cancel(key)

    def _ld_heartbeat_cancel_all(self) -> None:
        for key in list(_LD_HEARTBEATS):
            self._ld_heartbeat_cancel(key)

    def _ld_heartbeat_start(self, chat: str, key: str, turn_id: str) -> None:
        self._ld_heartbeat_cancel(key)
        try:
            task = asyncio.get_running_loop().create_task(
                self._ld_heartbeat_loop(chat, key, turn_id))
        except RuntimeError:
            return
        _LD_HEARTBEATS[key] = task

    async def _ld_heartbeat_loop(self, chat: str, key: str, turn_id: str) -> None:
        """Working 心跳：只更新面板 header 的耗时，终态必须 cancel（V2）。

        ⚠️ **心跳是第二个 CardKit 写者**（另一个是帧路径）。两者写的是同一个 ``panel`` 元素，
        而序号/uuid 都从 ``state`` 里现算 ⇒ 撞车会拿到 ``200770``（uuid 重复消费）或
        ``300317``（序号乱序，会被判成卡级死法）。收口全在 `_ld_heartbeat_tick`：
        撞上锁就跳过这一拍、拿到锁后重读 state。见 `_ld_stream_frame_structured` 的
        docstring（V4.1 真机实测）。
        """
        try:
            while True:
                await asyncio.sleep(_LD_HEARTBEAT_INTERVAL)
                if await self._ld_heartbeat_tick(chat, key) in ("stop", "dead"):
                    return
        except asyncio.CancelledError:
            return
        except Exception:
            logger.debug("[larkdeck] heartbeat 异常退出", exc_info=True)
        finally:
            if _LD_HEARTBEATS.get(key) is asyncio.current_task():
                _LD_HEARTBEATS.pop(key, None)

    async def _ld_heartbeat_tick(self, chat: str, key: str) -> str:
        """一拍心跳（返回值就是这一拍的全部可能结局，测试直接钉这几档）:

        * ``"skip"``      —— 帧路径正持着回合写锁（**不排队**：心跳只是补「模型不出字时
          耗时跳秒」，晚一拍无害；排队反而会把写窗口拖长），或 seed 后面板闸门还没开。
        * ``"stop"``      —— 回合状态没了 / 不是结构化 / 已降级 ⇒ 心跳该收工。
        * ``"unchanged"`` —— 面板签名与页脚整串都与已写成功的那份一致 ⇒ 没有值得发的写。
        * ``"wrote"``     —— 真的写了元素（**panel 与 footer 是两笔**，各自独立判定：
          V084 起面板缺失不再连页脚一起跳过，所以 `"wrote"` 也可能是**只写了页脚**）。
        * ``"failed"``    —— 写了但失败（非卡级死法）：**如实上报**，不伪装成 `"unchanged"`；
          已消费的 `seq` 会落账，避免下一拍复用同号（飞书 300317）。
        * ``"dead"``      —— 撞上卡级死法码 ⇒ 已标降级，帧路径会改走回落车道。
        """
        lock = self._ld_card_lock(key)
        if lock.locked():
            return "skip"
        async with lock:
            state = self._ld_stream_get(key)      # ⚠️ 锁内重读：锁外那份可能已被帧路径推进
            if not state or state.get("engine") != "structured":
                return "stop"
            if _ld_visual_engine() != "structured":
                # 引擎被热切换（`/larkdeck config reload`）⇒ 立即收工：否则本心跳会与
                # legacy 车道的写者并存（审计 A 中-2 复现过同卡同 seq 的重复 uuid）。
                return "stop"
            if state.get("engine_stamp") == "degraded" or not state.get("card_id"):
                return "stop"
            if state.get("ck_panel_dead"):
                return "stop"               # V075：合卡写已判死，心跳收工（帧路径会 DEGRADE）
            # V084（A 路 4）：面板缺失**不等于**页脚缺失 —— 过去这里直接 `return "unchanged"`
            # 把页脚那一笔也跳过了，`unified_panel=false`（`ck_has_panel=False`）时模型不出字
            # 就**没有任何东西在动**（状态词+耗时冻结），恰好废掉 C4 的"唯一还在动的东西"。
            panel_usable = not (state.get("ck_panel_missing") or not state.get("ck_has_panel"))
            if not panel_usable and _cards.CARDKIT_FOOTER_ID not in self._ld_ck_elems(state):
                return "unchanged"          # 面板与页脚都没有 ⇒ 真的没东西可写
            if self._ld_panel_is_stale(chat, state):
                return "skip"               # V075 P2：seed 后、新回合清空前不画旧 snapshot
            # V084（v0.7.16）：状态词走**唯一判据** `_ld_live_status`，不再硬编码
            # `status="processing"`。心跳只可能在回合存活期间跑（state 还在 `_ld_streams`
            # 里），判据只会给出 live 词；`segment_final=False` —— 心跳**永远不许**自己写 ✅。
            live_status = self._ld_live_status(
                chat_id=chat, key=key, message_id=state.get("message_id"),
                segment_final=False) or "processing"
            view = self._ld_cardview(
                chat, str(state.get("last_rendered_body") or ""), status=live_status,
                started=state.get("t0"), message_id=state.get("message_id"))
            self._ld_apply_hb_title(view, state)
            # ⚠️ **不许**在这里自己拼标题：帧路径的标题由 `_ld_cardview` 按「回合墙钟 +
            # 真实步数」统一算（V4.5）。曾经这里用墙钟 + **trim 后**的步数另算一份，
            # 结果同一张卡的两帧在 30.0s/0 步 与 2.0s/0 步 之间互跳（审计 B 实测）。
            panel_usable = panel_usable and bool(getattr(view, "panel_enabled", False))
            partial, signature, round_updates = _ck_panel_partial_for_state(view.panel, state)
            footer_text = view.footer or " "
            panel_changed = bool(panel_usable and signature != state.get("ck_panel_sig"))
            # V084：页脚也要跟着心跳走 —— 「模型不出字」时它是**唯一**还在动的东西
            # （状态词 + 实时耗时）。⚠️ 判定必须在 `unchanged` 早退**之前**：否则面板
            # 签名没变就把状态词/耗时一起跳过，用户看到的页脚会冻结（C 路审计点名）。
            footer_changed = bool(
                _cards.CARDKIT_FOOTER_ID in self._ld_ck_elems(state)
                and not state.get("ck_footer_missing")      # A 路 3：元素已判死，别再重试
                and state.get("ck_footer") != footer_text)
            if not panel_changed and not footer_changed:
                return "unchanged"
            seq = _ck_seq(state)
            updated = dict(state)
            if panel_changed:
                seq += 1
                res = await self._ld_ck_partial(
                    str(state["card_id"]), "panel", partial, seq)
                if not res.ok:
                    # ⚠️ 失败必须**说出来**（审计 A 中-3：旧写法把「写失败」伪装成 unchanged、
                    # 把「卡级死法」伪装成 stop，tick 里一行日志都不打、也不落账 ⇒
                    # 面板耗时冻结 + 每 3 秒静默重试同号，真机上完全无迹可寻）。
                    if int(res.code) == 300313:
                        # 元素不存在：标死即可，别把它当车道死法、也别每 3 秒重试同号。
                        # ⚠️ 用 `updated`（**不是拍首的 state**）+ 落账已消费的 seq：
                        # 否则会把同拍/前拍已经成功的 panel 签名与序号一起回滚 ⇒
                        # 下一拍复用刚成功的同一个 (seq, uuid) ⇒ 200770 死循环 / 300317 降级。
                        self._ld_stream_put(key, dict(
                            updated, ck_panel_missing=True, ck_seq=seq))
                        _log_ck_decor_write_failed_once(
                            [_CkOp("panel", "", _CK_ROLE_PANEL)], res.code, msg=res.msg)
                        return "failed"
                    if res.code in _CARD_DEATH_DECOR_CODES:
                        # v0.7.23：心跳这条**同步**路径撞到卡级死法时也**先续命**
                        # （与帧路径共用单入口）；续命失败才降级。0.7.22 只改到了
                        # `_ld_hb_merge_stream` 那条分支，这里是 tick 实际走的那条。
                        _revived = await self._ld_structured_degrade(
                            chat, updated, updated,
                            str(updated.get("last_rendered_body") or updated.get("last") or " "),
                            int(res.code), status=_LD_STATUS_TOOL_RUNNING)
                        if _revived:
                            # 续命成功也要落账：`ck_expired_code` 是 `/larkdeck status --detail`
                            # 唯一的证据来源（不写回就等于没发生过）。
                            self._ld_stream_put(key, dict(updated, ck_seq=seq))
                        else:
                            self._ld_stream_put(key, dict(
                                updated, ck_degrade=res.code, engine_stamp="degraded",
                                card_id="", ck_seq=seq))
                            _log_ck_degrade_once(res.code)
                        return "dead"
                    _log_ck_decor_write_failed_once(
                        [_CkOp("panel", "", _CK_ROLE_PANEL)], res.code, msg=res.msg)
                    # ⚠️ 这一笔已经消费掉 seq ⇒ 必须落账（与页脚失败同一条纪律）：
                    # 不落账 ⇒ 下一拍复用同号 ⇒ 飞书 300317 ⇒ 被当成卡级死法整卡降级。
                    updated["ck_seq"] = seq
                    _ck_window_note(updated, time.monotonic())
                    self._ld_stream_put(key, updated)
                    return "failed"
                updated["ck_panel_sig"] = signature
                updated.update(round_updates)
            if footer_changed:
                seq += 1
                fres = await self._ld_ck_batch(
                    str(state["card_id"]),
                    [_CkOp(_cards.CARDKIT_FOOTER_ID, footer_text, _CK_ROLE_DECOR)], seq)
                if fres.ok:
                    updated["ck_footer"] = footer_text
                else:
                    _log_ck_decor_write_failed_once(
                        [_CkOp(_cards.CARDKIT_FOOTER_ID, footer_text, _CK_ROLE_DECOR)],
                        fres.code, msg=fres.msg)
                    if int(fres.code) == 300313:
                        # 元素不存在（A 路 3）：标死，别每 3 秒重试同一个不存在的元素 ——
                        # 与面板那一拍**对称**（旧写法只记日志，落尾谎报 `wrote`、
                        # 每拍还涨序号）。标死后本回合 tick 早退。
                        self._ld_stream_put(key, dict(
                            updated, ck_footer_missing=True, ck_seq=seq))
                        return "failed"
                    if fres.code in _CARD_DEATH_DECOR_CODES:
                        # 只改页脚时撞上卡级死法（面板那一拍没变 ⇒ 上面那条分支没跑到）：
                        # 与面板失败同一处置，别每 3 秒重试同一个死号。
                        self._ld_stream_put(key, dict(
                            updated, ck_degrade=fres.code, engine_stamp="degraded",
                            card_id="", ck_seq=seq))
                        _log_ck_degrade_once(fres.code)
                        return "dead"
                    # 其它失败（A 路 2）：**不许**落尾谎报 `wrote`，与面板那一拍一致；
                    # 但**必须**把这一拍已经消费掉的 seq 落账（否则下一拍重发同一个
                    # `seq` ⇒ 飞书 `300317 sequence number compare failed` ⇒ 误判卡级死法）。
                    updated["ck_seq"] = seq
                    _ck_window_note(updated, time.monotonic())
                    self._ld_stream_put(key, updated)
                    return "failed"
            updated["ck_seq"] = seq
            _ck_window_note(updated, time.monotonic())
            self._ld_stream_put(key, updated)
            return "wrote"


    @staticmethod
    def _ld_icon_token(name: str) -> str:
        """工具名 → `standard_icon` token。**语义与 CLS `_resolve_tool_descriptor` 逐条对齐**（V4.18）：

        归一化（lower + `-`→`_`）后做「**精确匹配 或 `alias_` 前缀匹配**」——**不是子串匹配**
        （旧写法把 `mem0_search` 判成了 `search_outlined`，而 CLS 那边它落到
        `setting-inter_outlined`）。未知工具回落 CLS 的 fallback。

        顺序：**CLS 表 → 本地已登记扩展 → fallback**（见 `ICON_ALIASES_LOCAL_EXTRA`；审计 A
        实测 CLS 不含 `terminal`，而 Hermes 的 shell 工具就叫这个名字 —— 偏差登记在案，
        不会遮住任何 CLS 别名）。
        """
        normalized = str(name or "").strip().lower().replace("-", "_")
        for alias, token in _cardview.ICON_ALIASES:
            if normalized == alias or normalized.startswith(alias + "_"):
                return token
        for alias, token in _cardview.ICON_ALIASES_LOCAL_EXTRA:
            if normalized == alias or normalized.startswith(alias + "_"):
                return token
        return _cardview.ICON_FALLBACK

    def _ld_cardview(self, chat: str, answer: str, *, status: str = "processing",
                     finalize: bool = False, started: Optional[float] = None,
                     message_id: Optional[str] = None,
                     include_process: bool = True) -> "_cardview.CardView":
        """从面板快照构造结构化视图（V1 canary）。

        ``started`` 喂**页脚**：用户 2026-09-17 指定的页脚阅读顺序是「状态 → 时长 → 模型 →
        ctx」（**v0.7.2 起没有短码** —— 用户 2026-09-21：「我从来没有提过这个要求」；
        短码只进日志自检行）。结构化路径曾经漏了时长（`started` 没传），真机截图一眼看出来
        （`✅ 已完成 · 🧠 deepseek-flash · ctx …` 中间少了 `⏱ 12.3s`）。

        ⚠️ ``message_id`` **形参保留**（v0.7.2 起页脚不再用它）：它是「有 message_id 也
        不许把短码挂上去」这条反向守卫的入口（`test_v4_17b` 按状态 × 有无 mid 全枚举扫整卡），
        删掉它等于把那条守卫的**输入**一并删掉。

        ``include_process=False``（V075 seed 专用）：**不读** `_panel.snapshot(chat)`，
        只建空面板壳。seed 与 `on_stream_start` 跨钩子队列无序，seed 时刻没有合法键
        判定“当前回合归属”；不读旧快照是唯一 fail-closed 语义。面板元素照建，后续帧
        再按正常逻辑填入当前数据。
        """
        snap = (_panel.snapshot(chat) or {}) if include_process else {}
        rounds: List["_cardview.ReasoningRoundView"] = []
        for index, item in enumerate(snap.get("rounds") or []):
            if not isinstance(item, dict):
                continue
            rounds.append(_cardview.ReasoningRoundView(
                index=index,
                text=_cards.truncate(str(item.get("text") or ""),
                                     _cfg_int("max_reasoning_chars",
                                              _cards.MAX_REASONING_CHARS)),
                elapsed_ms=item.get("elapsed_ms"), finalized=bool(item.get("finalized"))))
        tools: List["_cardview.ToolStepView"] = []
        for item in snap.get("tools") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "tool")
            preview = str(item.get("preview") or "")
            try:
                detail = _cards._detail_safe(preview)  # type: ignore[attr-defined]
            except Exception:
                detail = preview
            cap = _cfg_int("max_tool_result_chars", _cards.MAX_TOOL_RESULT_CHARS)
            tools.append(_cardview.ToolStepView(
                name=name, title=name, status=str(item.get("status") or "running"),
                duration_ms=item.get("duration_ms"), detail=detail,
                result_block=_cards.truncate(str(item.get("result_block") or ""), cap),
                error_block=_cards.truncate(str(item.get("error_block") or ""), cap),
                icon_token=self._ld_icon_token(name)))
        total_ms = sum(int(r.elapsed_ms or 0) for r in rounds)
        if started:
            # V4.5：**帧路径与心跳必须同一口径**（审计 B 实测同一张卡 30.0s/0 步 ↔ 2.0s/0 步
            # 互跳）：标题里的耗时统一取「回合墙钟」，推理轮总时长只在拿不到 t0 时兜底。
            try:
                total_ms = max(0, int((time.monotonic() - float(started)) * 1000))
            except (TypeError, ValueError, OverflowError):
                pass
        collapsed_hint = ""
        total_tools = len(tools)
        total_rounds = len(rounds)
        # V4.5：既有配置在结构化车道上也要生效（审计 B 中-4）——
        # `max_panel_steps`（plugin.yaml 默认 30）曾在这里写死 20，等于把用户的配置吃掉。
        # §9.4：步数上限 = min(用户配置, 元素预算推导出的封顶 20)。工具步按
        # 「标题 + 细节 + Result」≈3 元素/步估，20 步 ≈60 元素，离 180 的墙壁还有余量给推理轮；
        # 而 `max_panel_steps` 的 plugin.yaml 默认是 30，直接照抄会撞墙 ⇒ 这里取小。
        max_steps = max(1, min(_cfg_int("max_panel_steps", 20), 20))
        if total_tools > max_steps:
            collapsed_hint = _i18n.t("panel.trimmed", n=total_tools - max_steps)
            tools = tools[-max_steps:]
        max_rounds = 20
        if total_rounds > max_rounds:
            extra = _i18n.t("panel.rounds_trimmed", n=total_rounds - max_rounds)
            collapsed_hint = f"{collapsed_hint} {extra}".strip()
            rounds = rounds[-max_rounds:]
        elapsed_s = total_ms / 1000.0
        title: Any
        if total_tools and (total_rounds or snap.get("reasoning")):
            title = _i18n.i18n_text(
                "panel.summary_both_one" if total_tools == 1 else "panel.summary_both",
                elapsed=_cards.format_elapsed(elapsed_s), n=total_tools)
        elif total_tools:
            title = _i18n.i18n_text(
                "panel.sec_tools_one" if total_tools == 1 else "panel.sec_tools", n=total_tools)
        elif total_rounds or snap.get("reasoning"):
            title = (_i18n.i18n_text("panel.sec_thinking",
                                     elapsed=_cards.format_elapsed(elapsed_s))
                     if elapsed_s > 0 else _i18n.i18n_text("panel.sec_thinking_plain"))
        else:
            title = _i18n.i18n_text("panel.title")     # 无过程数据：不再显示假摘要
        panel = _cardview.PanelView(
            title=title,
            # ⚠️ 这里是**终态语义**（V4.5：与 legacy 同一条配置）：收尾整卡 / `/stop` 重绘 /
            # 静态 send 用它。**运行中**的两个建卡实体在建好 view 后显式覆盖成
            # `streaming_panel_expanded`（A1，见 seed 建卡与封卡切新卡两处）——
            # 别在这里改默认值，那会让收尾也跟着展开。
            expanded=bool(_cfg("panel_expanded")),
            tools=tools,
            reasoning_rounds=rounds if _ld_show_reasoning() else [],
            collapsed_hint=collapsed_hint,
            border={"processing": "grey", "completed": "green",
                    "stopped": "yellow", "error": "red"}.get(status, "grey"),
            # 工具行图标形态（用户 2026-09-22 口径：官方线性图标做文本前缀 = 统一灰、0px 偏差）
            tool_icon_mode=str(_cfg_raw("tool_row_icon") or "line").strip().lower(),
        )
        # V4.17（用户口径）：页脚**不再挂 🔖 短码** —— 它从来不是用户的要求，
        # 是 V2/V3 阶段内部审计为「截图↔日志对齐」加的。短码仍进日志自检行（`_ld_trace_id`），
        # 只是不出现在用户看得见的卡片上。页脚字段对齐同类插件：状态 · 时长 · 模型 · ctx。
        base_footer = self._ld_footer(chat_id=chat, started=started, status=status,
                                      turn_card=True) or ""
        return _cardview.CardView(
            answer=answer,
            # V4.5：关掉面板的人不该还看到面板。
            # ⚠️ 流式 seed 时**必须保留**面板元素：卡片结构在建实体那一刻定死，之后只有
            # `card_element.content` 能改 ⇒ seed 不建面板 = 这一回合永远没有面板（工具行没地方放）。
            # 「系统提示那种空面板冗余」由非流式车道（`_ld_render_card`）单独处理。
            panel_enabled=bool(_cfg("unified_panel")),
            footer=base_footer,
            footer_enabled=bool(_cfg("footer")), panel=panel,
            header_enabled=_ld_card_status_header_enabled(),
            header_status=status,
            header_title=_i18n.i18n_text(
                {"processing": "card.status_processing", "completed": "panel.status_ok",
                 "stopped": "panel.status_stopped", "error": "panel.status_error",
                 _LD_STATUS_WAITING: "panel.status_waiting",
                 # V084：进行中的四个新词（顶栏默认关，登记只为将来打开时不显示"处理中"）
                 _LD_STATUS_GENERATING: "panel.status_generating",
                 _LD_STATUS_TOOL_RUNNING: "panel.status_tool_running",
                 _LD_STATUS_WAITING_UPSTREAM: "panel.status_waiting_upstream",
                 _LD_STATUS_CLARIFY_WAITING: "panel.status_clarify_waiting"}.get(
                     status, "card.status_processing")))

    @staticmethod
    def _ld_apply_hb_title(view: Any, state: Optional[Dict[str, Any]]) -> Any:
        """把流状态里的 `hb_title` 合并进 view 的 panel header（V075）。

        所有会重建 view 的路径（结构化帧、插件 3s tick、心跳合卡）都必须走这里，
        否则 3s tick 会把上游 Working 标题擦回普通摘要，用户只能看到一闪。

        V081：`hb_title` 是 :func:`_ld_hb_note` 的双语节点（老状态里可能是裸字符串，
        兼容保留）；两种形状都交给 `cardview.title_with_note` 逐语言合并。
        """
        note = (state or {}).get("hb_title") if isinstance(state, dict) else None
        if isinstance(note, str):
            note = note.strip()
        elif not isinstance(note, dict):
            note = None
        panel = getattr(view, "panel", None)
        if note and panel is not None:
            panel.title = _cardview.title_with_note(getattr(panel, "title", ""), note)
        return view

    async def _ld_ck_delete(self, card_id: str, element_ids: List[str],
                           seq: int) -> "_CkResult":
        """删元素（`batch_update` 的 `delete_elements` 动作）。

        用途：**预加载提示**（aiduPOP 形态）在首个正文 token 到达时被摘掉 ——
        它在建卡时插入，绝不能留到正文开始长之后（那会变成正文上方一行多余的字）。
        """
        reqs = self._ld_ck_requests()
        if reqs is None:
            return _CkResult(False, 0, "没有 CardKit SDK")
        actions = [{"action": "delete_elements",
                    "params": {"element_ids": list(element_ids)}}]
        resp = await self._ld_write_with_retry(
            lambda: reqs.batch_update(card_id, actions, int(seq), f"ld-{card_id}-d{seq}"),
            self._client.cardkit.v1.card.batch_update, "删除元素")
        return _CkResult(_ld_response_code(resp) == 0, _ld_response_code(resp),
                         str(getattr(resp, "msg", "") or ""))

    async def _ld_ck_partial(self, card_id: str, element_id: str,
                             partial: Dict[str, Any], seq: int) -> "_CkResult":
        """结构化面板整段替换（partial_update_element，顶层不带 tag）。"""
        reqs = self._ld_ck_requests()
        if reqs is None:
            return _CkResult(False, 0, "没有 CardKit SDK")
        actions = [{"action": "partial_update_element",
                    "params": {"element_id": element_id, "partial_element": partial}}]
        resp = await self._ld_write_with_retry(
            # ⚠️ uuid 前缀必须是**独立命名空间**（审计 A 中-2 实测的撞车）：`s{seq}` 被
            # `_ld_ck_settings`（会话列表预览）用着 —— 两条路径共用同一个 (card, seq) 前缀时，
            # 只要有一次 engine 热切换/并发，同卡同 seq 就会出现**两份 uuid 相同的写**
            # （真机形状 = 200770 `this UUID has been recently consumed`）。
            lambda: reqs.batch_update(card_id, actions, int(seq), f"ld-{card_id}-p{seq}"),
            self._client.cardkit.v1.card.batch_update, "结构化面板")
        return _CkResult(_ld_response_code(resp) == 0, _ld_response_code(resp),
                         str(getattr(resp, "msg", "") or ""))

    def _ld_card_lock(self, key: str) -> "asyncio.Lock":
        """取**回合级** CardKit 写锁（同一回合的写串行；见 `_ld_stream_frame_structured`）。

        为什么锁键是回合 key 而不是 card_id：``_ld_ck_split`` 会在回合中途换卡，而
        「同一回合的写串行」才是保证（新卡的 seq 从 0 重来，撞上旧卡的写也不会串行化）。

        ⚠️ 用 ``getattr`` 懒建而不是在 ``_ld_setup`` 里预置：本文件有好几条「构造期异常
        被上层吞掉」的路径（见 `_ld_known` 的说明），锁表缺了只该退化成「没有锁」这一种
        可解释状态，不该在帧路径上抛 ``AttributeError``。
        """
        locks = getattr(self, "_ld_card_locks", None)
        if locks is None:
            locks = {}
            self._ld_card_locks = locks
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = asyncio.Lock()
        return lock

    async def _ld_revive_card(self, chat: str, state: Dict[str, Any], live: Dict[str, Any],
                              visible: str, code: int, *, status: str) -> bool:
        """**到期续命**：用结构化渲染器整卡 patch 同一张卡，把元素通道救回来（v0.7.20）。

        真机依据（2026-10-12 · `tests/probe_degrade_lane.py`，记录见
        `docs/internal/audits/v0.7.20/consensus.md`）：
          * **V2**：飞书侧流式会话约 **606 秒**到期，之后元素写吃 `300309`（全程只写元素也一样）；
          * **V2b**：到期后发一次**结构化整卡 patch（`streaming_mode=true`）** ⇒ 元素写**复活**；
          * **V1b**：带 `streaming_mode=true` 的整卡 patch **不关**元素通道
            （旧结论「整卡 patch 之后写元素必 300309」只成立于把流式位关掉的那种 patch）；
          * **V1/V3**：整卡 patch 能带嵌套子面板，且**不会顶开**用户手动收起的面板。
        ⇒ 到期**不必**降级成 legacy markdown（那会把面板拍平）——续命后继续走元素车道。

        **失败方向只做加法**：任何一步不成立都返回 `False`，由调用方回落今天的 DEGRADE 行为
        （B 路阻断项：不许出现「续命之后比 legacy 更差」——尤其**面板被摘掉**）。
        """
        message_id = str(state.get("message_id") or "")
        if not message_id:
            return False
        try:
            view = self._ld_cardview(chat, _sanitize_for_send(visible) or " ",
                                     status=status or _LD_STATUS_GENERATING)
            # 降载**前**这张卡本来有没有面板：有 ⇒ 面板必须是「被摘掉」才拒绝续命；
            # 本来就没有（回合还没过程数据）⇒ 无面板是正常形态，照续命。
            _had_panel = '"collapsible_panel"' in json.dumps(
                _cardview.entity_skeleton(view), ensure_ascii=False)
            card = self._ld_fit_structured_card(view)
        except Exception:      # pragma: no cover - 防御性
            logger.debug("[larkdeck] 续命：结构化整卡构造失败", exc_info=True)
            return False
        # 「不许比 legacy 更差」：面板是状态色的唯一载体 ⇒ 被摘掉就不算续命成功；
        # 超元素/字节墙的卡也不发（`_ck_create_wall` 是本地闸门，与服务端同口径）。
        blob = json.dumps(card, ensure_ascii=False)
        if '"collapsible_panel"' not in blob:
            # ⚠️ 「没有面板」分两种，绝不能一刀切（v0.7.22 实测）：
            #   ① 本回合**本来就没有**过程数据（心跳先撞到期、模型还在憋第一段）⇒ 面板为空是
            #      正常形态，照样续命（卡上还有正文，救回元素通道才有意义）；
            #   ② 有过程数据、却被**降载摘掉**了 ⇒ 才是 B 路的阻断项「比 legacy 更差」⇒ 放弃。
            if not _had_panel:
                logger.info("[larkdeck] 续命：本回合无过程数据，按无面板续命（正常形态）")
            else:
                logger.info("[larkdeck] 续命放弃：整卡降载后把面板摘掉了（面板是状态色唯一载体）")
                return False
        wall = _ck_create_wall(card)
        if wall is not None:
            logger.info("[larkdeck] 续命放弃：整卡超墙（%s）", wall)
            return False
        card.setdefault("config", {})["streaming_mode"] = True   # 重新声明流式态（V1b/V2b 前提）
        updated = await self._ld_update_card(chat, message_id, card)
        if updated is None or not getattr(updated, "success", False):
            logger.warning("[larkdeck] 续命失败：整卡 patch 未成功（原码=%s）", code)
            return False
        live["ck_expired_code"] = code          # 留痕（状态里可查、/larkdeck status --detail 用）
        live["last_rendered_body"] = visible
        # ⚠️ 不动 `card_id`、不标 `engine_stamp="degraded"`：元素通道已经救回来了。
        _log_ck_revive_once(code)
        return True

    async def _ld_structured_degrade(self, chat: str, state: Dict[str, Any],
                                     live: Dict[str, Any], visible: str, code: int, *,
                                     status: str) -> bool:
        """卡级死法 ⇒ **同卡 DEGRADE**（legacy 渲染 + `engine_stamp=degraded`）；成功返回 True。

        §9.3 说 DEGRADE 是唯一同卡回退车道。审计 A（高-4/中-5）实测结构化路径有两条缝：
        footer/正文写拿到 `300309/300317` 时**完全不看码表**（正文直接 fail-open 掉 native，
        用户掉纯文本、卡冻住），而面板那条缝虽然会 patch，却**不把 `ck_seq`/`card_id` 落账**
        ⇒ 下一帧又从旧序号起重发一次、再 patch 一遍。这里把三处收成同一个动作。
        """
        # v0.7.20：程到期的第一反应是**续命**，不是降级（V2b 真机：整卡 patch 之后元素通道复活）。
        # 续命成功 ⇒ 面板/子面板/打字机全保住，本帧照旧走元素车道。
        if await self._ld_revive_card(chat, state, live, visible, code, status=status):
            return True
        live["ck_degrade"] = code
        live["engine_stamp"] = "degraded"
        _log_ck_degrade_once(code)
        fallback = self._ld_build_card(visible, streaming=False,
                                       panel=self._ld_panel(chat, report_empty=True),
                                       footer=self._ld_frame_footer({**state, "status": status}))
        updated = await self._ld_update_card(chat, str(state.get("message_id") or ""), fallback)
        if updated is None or not getattr(updated, "success", False):
            return False
        live["last_rendered_body"] = visible
        live["card_id"] = ""          # 账本切到 patch 车道：元素通道对这张卡已经不可用
        return True

    async def _ld_stream_frame_structured(self, text: str, *, finalize: bool,
                                          chat_id: Optional[str], reply_to: Optional[str],
                                          turn_id: str) -> bool:
        """V1 结构化流式帧（canary）的**串行化外壳**：整个帧体在一把按回合的异步锁里。

        为什么锁是**必须**的（2026-09-21 真机实测收口 · V4.1）：``elem_id=panel`` 是唯一
        会被**两条路径**写的元素 —— 帧路径（本方法）与工作心跳（``_ld_heartbeat_loop``）。
        两条路径都从同一份 ``state`` 里算 ``seq = _ck_seq(state) + 1``，而两次写入之间隔着
        ``await`` ⇒ 同一毫秒可能发出**两份 (seq, uuid) 一样、内容不同**的写。飞书对重复
        uuid 的应答是 ``code=200770 · ErrMsg: this UUID has been recently consumed``
        （``tests/probe_concurrent.py`` 实测复现）；而「两份写同时在路上、序号先后到达」
        拿到的是 ``300317``（``sequence number compare failed``）—— 那个码在
        `_CARD_DEATH_DECOR_CODES` 里，**会被判成卡级死法、把整卡降级**。
        一把锁同时关掉这两个洞：写窗口（算 seq → 发写 → 记账）永远只有一个持有者。

        ⚠️ 锁键是**回合 key**（``chat:turn_id``，与 ``_ld_streams`` 同一把尺子），不是
        card_id —— 切卡（``_ld_ck_split``）之后 card_id 会变，而「同一回合的写」仍必须串行。
        ⚠️ 心跳不排队：它撞上锁时**跳过这一拍**（见 `_ld_heartbeat_loop` 的 ``locked()`` 分支）。
        """
        chat = str(chat_id or "").strip()
        key = f"{chat}:{turn_id}" if turn_id else chat
        async with self._ld_card_lock(key):
            return await self._ld_stream_frame_structured_locked(
                text, finalize=finalize, chat=chat, key=key, reply_to=reply_to,
                turn_id=turn_id)

    async def _ld_stream_frame_structured_locked(self, text: str, *, finalize: bool,
                                                 chat: str, key: str,
                                                 reply_to: Optional[str],
                                                 turn_id: str) -> bool:
        """V1 结构化流式帧（canary）：seed 建结构化实体卡，后续帧替换面板 + 写正文。

        ⚠️ 本方法**必须在 `_ld_card_lock(key)` 内被调用**（唯一调用方是上面那个外壳）：
        它从 ``state`` 里算序号并发出 CardKit 写，而「序号/uuid 不撞车」这件事靠的正是
        「同一回合的写串行」—— 把这里挪到锁外，``200770`` 与 ``300317`` 会立刻回来。
        """
        state = self._ld_stream_get(key)
        now = time.monotonic()
        if state is None:
            if finalize:
                return False
            # ⚠️ V4.16：**seed 帧一律不写正文**。own 累积是**按 chat** 存的，新回合第一帧
            # 可能还留着上一回合的文本（`on_stream_start` 的清空与首帧有竞态）⇒ 用户会看到
            # 「新卡上先显示上一条回复的内容，随后再被改写」（2026-09-21 真机反馈 #9）。
            # 空正文 + 预加载提示正是我们要的形态，第一个 delta 到了自然长出来。
            display = ""
            # V075 P2 加固：同回合 boundary 重开允许画当前 snapshot；新回合 seed 先关面板闸门，
            # 直到 hook turn_id 变化/snapshot 清空（或 TTL 兜底）才允许 tick/心跳读过程数据。
            _reseed = self._ld_seed_is_reseed(chat, turn_id)
            try:
                _snap_before = _panel.snapshot(chat) or {}
            except Exception:            # pragma: no cover - 防御性
                _snap_before = {}
            _gate_turn: Optional[str] = (None if _reseed
                                         else str(_snap_before.get("turn_id") or ""))
            _gate_at = now if _gate_turn is not None else 0.0
            # V075 P2：seed 与 `on_stream_start` 跨队列无序 ⇒ seed 绝不读面板快照，
            # 只建空面板壳（元素必须保留，后续帧才有地方写过程数据）。
            view = self._ld_cardview(chat, display, started=now, include_process=False)
            # A1：这一份是**运行中**的建卡实体 ⇒ 展开态取 `streaming_panel_expanded`
            # （`_ld_cardview` 的默认值仍是终态语义 `panel_expanded`，收尾整卡才用它）。
            view.panel.expanded = bool(_cfg("streaming_panel_expanded"))
            view.loading_hint = True      # 建卡即插入「正在加载上下文...」（首字到达后删）
            made = await self._ld_ck_create(chat, answer=display, panel_text="",
                                            panel_tools_text="", reply_to=reply_to,
                                            structured_view=view)
            if made is None:
                return self._ld_stream_fail("structured 建实体失败")
            result, card_id, card_json = made
            message_id = getattr(result, "message_id", "") or ""
            if not message_id:
                return self._ld_stream_fail("structured 建卡成功但没拿到 message_id")
            self._ld_track(message_id, chat)
            _seed_partial, _seed_sig, _seed_updates = _ck_panel_partial_for_state(view.panel)
            self._ld_stream_put(key, {
                "message_id": message_id, "chat_id": chat, "t0": now, "last": text,
                "last_at": now, "frames": 0, "skipped": 0, "strips": 0,
                "card_id": card_id, "ck_seq": 0, "engine": "structured",
                "ck_elems": _ck_elems_from_card(card_json),
                # V075：外层 `panel` 不在 `ck_elems` 白名单里，必须显式扫卡记录，
                # 心跳合卡才有可靠的存在性判据（`"panel" in ck_elems` 恒假）。
                "ck_has_panel": _ck_has_panel_from_card(card_json),
                # ⚠️ 提示元素**不在** `ck_elems` 白名单里（那张表只收流式三件套），
                # 「有没有提示」必须靠这个显式标志判断 —— 2026-09-21 实测：
                # 建卡 JSON 里明明有 loading_hint，成员判断却是 False。
                "ck_loading": True,
                "ck_panel_sig": _seed_sig,
                "last_rendered_body": display, "last_failed_frame": "",
                "session_id": _panel.bound_session_id(chat) or "",
                "turn_id": str(turn_id or ""),
                "panel_gate_turn": _gate_turn, "panel_gate_at": _gate_at,
                **_seed_updates,
            })
            self._ld_seed_note(chat, turn_id)
            self._ld_heartbeat_start(chat, key, turn_id)
            _context.note_frame_ok()
            return True
        if self._ld_body_source() == "own" and self._ld_seed_failure_active(chat):
            return self._ld_stream_fail("structured 拒绝 F4 合成帧窗口")
        # ⚠️ **世代补种**（V4.6，审计 A 中-1 实测）：seed 帧可能早于第一个 delta（那一刻正文桶
        # 还不存在，gen=0），随后 `on_stream_delta` 把桶建成 gen>=1。结构化路径过去**没有**这一段
        # （legacy 有，见 `_ld_stream_frame` 里的同形分支）⇒ `_ld_stream_own_text` 的世代守卫
        # 每帧都按「漂移」fail-open 成空正文，正文元素一直写占位符 `⏳ 正在生成…`，
        # 只有收尾帧靠 core 权威终稿兜底才把正文补上 —— **打字机在结构化下等于没有**。
        if (self._ld_body_source() == "own"
                and int(state.get("answer_gen") or 0) == 0):
            try:
                _gen = _panel.answer_generation(chat, require_binding=True)
            except Exception:            # pragma: no cover - 防御性
                _gen = 0
            if _gen > 0:
                state = {**state, "answer_gen": _gen}
                self._ld_stream_put(key, state)
        # 2026-09-24 用户截图：clarify 边界把主卡收尾成「💬 等待你的选择...」+ 面板
        # `clarify · Running`；点击成功后核心还要等阻塞工具返回（真机 36.96s）才发
        # `post_tool_call`，这段时间主卡永远停在那一行。修法：识别这个占位帧，**不关流**，
        # 原地写等待文案；点击处理器随后在同一张卡上写「已收到选择」+ 面板标 ok，
        # 后续 delta 继续更新同一张卡。见 `_ld_clarify_refresh_card`。
        clarify_boundary = bool(
            finalize
            and (_is_clarify_boundary_text(text)
                 or _panel_has_running_clarify(chat)))
        if clarify_boundary:
            finalize = False
        display = self._ld_body_text(text, chat, finalize=finalize, stream_state=state,)
        if clarify_boundary:
            # 占位文案整段替换成我们的等待文案；如果有已累积正文就保留
            # （不要让边界把用户已经看到的半段话擦掉）。
            if _is_clarify_boundary_text(text):
                display = _i18n.t("clarify.main_waiting")
            else:
                display = str(display or "").strip() or _i18n.t("clarify.main_waiting")
        offset = int(state.get("ck_offset") or 0)
        visible = display[offset:]
        if _card_body_bytes(visible) > _CK_SPLIT_SEAL_AT:
            split_state = await self._ld_ck_split(chat, display, state, offset, reply_to, now)
            if split_state is None:
                return self._ld_stream_fail("structured 正文超过单卡上限且切不出新卡")
            state = split_state
            self._ld_stream_put(key, state)
            offset = int(state.get("ck_offset") or 0)
            visible = display[offset:]
        # V084：状态词走**唯一判据**。`segment_final=finalize` —— 收尾帧照旧乐观 ✅
        # （**不许**要求"流已 pop"：正常 finalize 渲染时流往往还在，计划 §1 的阻断点）；
        # 中间帧只会拿到 live 词或空串（空串时回落旧口径 processing）。
        status = self._ld_live_status(
            chat_id=chat, key=key, message_id=state.get("message_id"),
            segment_final=bool(finalize)) or ("processing" if not finalize else "completed")
        # V075：finalize 或**真实可见正文**变化 ⇒ 清心跳标题；否则把 hb_title 合并进 panel。
        # ⚠️ 不能用 raw `text` 判定：own 模式下 core 帧会叠加工具进度行，进度变化会把
        # Working 标题误擦掉（审计 A 实测）。`last_rendered_body` 是这张卡上一次真正渲染的正文段。
        if finalize or visible != str(state.get("last_rendered_body") or ""):
            if state.get("hb_title"):
                state = {**state, "hb_title": ""}
                self._ld_stream_put(key, state)
        cached_panel = state.get("ck_panel_cache") if finalize else None
        view = self._ld_cardview(chat, visible, status=status, finalize=finalize,
                                 started=state.get("t0"),
                                 message_id=state.get("message_id"))
        if (finalize and cached_panel
                and not (view.panel.reasoning_rounds or view.panel.tools
                         or view.panel.collapsed_hint)
                and _restore_panel_view_cache(view.panel, cached_panel)):
            # 真机 2026-09-24：background review 的 on_stream_start 先清空面板桶，
            # 主回合收尾帧随后才到 ⇒ 快照为空、收尾卡面板空白。回退到流缓存。
            logger.info("[larkdeck] 收尾面板快照为空，已从流状态缓存恢复"
                        "（rounds=%d tools=%d）", len(view.panel.reasoning_rounds),
                        len(view.panel.tools))
        self._ld_apply_hb_title(view, state)
        # 每一帧都把本回合自己的面板数据写进流状态，作为收尾帧空快照的兜底。
        _cache = _panel_view_cache(view.panel)
        if _cache is not None and (_cache.get("rounds") or _cache.get("tools")
                                   or _cache.get("collapsed_hint")):
            state = {**state, "ck_panel_cache": _cache}
            self._ld_stream_put(key, state)
        card_id = str(state.get("card_id") or "")
        if not card_id:
            return self._ld_stream_fail("structured 状态缺 card_id")
        seq = _ck_seq(state)
        live = dict(state)
        if clarify_boundary:
            # 点击处理器靠这个标记确认「这张卡还停在等待澄清的边界上」，避免后续
            # 新回合/新卡被误写「已收到选择」。
            live["ck_clarify_waiting"] = True
        else:
            live.pop("ck_clarify_waiting", None)
        # 预加载提示（aiduPOP 形态）：建卡时插入，**首个正文 token 到达即删**。
        # 删不掉就下一帧再试；收尾帧一律置 False（整卡 patch 不带它）。
        if finalize:
            live["ck_loading"] = False
        elif live.get("ck_loading", False) and visible:
            # ⚠️ 重试**必须换号**（审计 C P2-1/P2-2 的反面）：同 seq ⇒ 同 uuid，而
            # 「第一次其实生效了、只是响应丢了」那种失败下，同 uuid 重发会一直撞
            # 200770（`this UUID has been recently consumed`）⇒ 提示永远摘不掉、每帧白写一次。
            # 换号后第二次若拿到 300313（元素不存在）就说明**其实已经删掉了**，按成功收口。
            seq += 1
            _hint_res = await self._ld_ck_delete(card_id, [_cardview.LOADING_HINT_ID], seq)
            # ⚠️ 「其实已经删掉了」**只能靠 msg 里点名自己**来判（`bad_element_id()` 仅在
            # 300313 上解析）：300313 同时是「子元素类型非法」（P0：plain_text 进
            # collapsible_panel）那张卡的拒收码 —— 一律当成「已删掉」会把真失败吞掉。
            if _hint_res.ok or _hint_res.bad_element_id() == _cardview.LOADING_HINT_ID:
                live["ck_loading"] = False
            else:
                _tries = int(live.get("ck_loading_tries") or 0) + 1
                live["ck_loading_tries"] = _tries
                if _tries >= _CK_LOADING_MAX_TRIES:
                    # 放弃重试：收尾整卡 patch 本来就不含提示元素 ⇒ 用户最终看不到它。
                    # 但**必须留痕**，否则「提示一直挂在正文上方」在日志里查不出原因。
                    logger.warning(
                        "[larkdeck] 预加载提示删除连续失败 %d 次（最后一次 code=%s %s），"
                        "放弃重试，等收尾整卡 patch 摘除", _tries, _hint_res.code, _hint_res.msg)
                    live["ck_loading"] = False
        view.loading_hint = bool(live.get("ck_loading", True) and not visible)
        partial, signature, round_updates = _ck_panel_partial_for_state(view.panel, state)
        if view.panel_enabled and signature != state.get("ck_panel_sig"):
            seq += 1
            res = await self._ld_ck_partial(card_id, "panel", partial, seq)
            _ck_window_note(live, now)
            if not res.ok:
                if (res.code in _CARD_DEATH_DECOR_CODES
                        and await self._ld_structured_degrade(chat, state, live, visible,
                                                              res.code, status=status)):
                    live["ck_seq"] = seq          # 中-5：用掉的序号必须落账，别让下一帧重号
                    self._ld_stream_put(key, live)
                    _context.note_frame_ok()
                    return True
                _log_ck_decor_write_failed_once(
                    [_CkOp("panel", "", _CK_ROLE_PANEL)], res.code, msg=res.msg)
            else:
                live["ck_panel_sig"] = signature
                live.update(round_updates)
        footer_text = self._ld_frame_footer({**state, "status": status}) or " "
        if (_cards.CARDKIT_FOOTER_ID in self._ld_ck_elems(state)
                # V084（A′ 路 4）：元素级死法必须**跨路径一致** —— tick 标死之后，
                # 帧路径不许再每帧重写一个不存在的元素（每帧 300313 + 日志）。
                # 恢复路径是收尾帧的**整卡 patch**（它会把 footer 元素重新建出来，
                # 随后本回合状态被丢弃 ⇒ 标记自然消失），不是元素级重试。
                and not state.get("ck_footer_missing")
                and state.get("ck_footer") != footer_text):
            seq += 1
            fres = await self._ld_ck_batch(
                card_id, [_CkOp(_cards.CARDKIT_FOOTER_ID, footer_text, _CK_ROLE_DECOR)], seq)
            if fres.ok:
                live["ck_footer"] = footer_text
            elif (fres.code in _CARD_DEATH_DECOR_CODES
                  and await self._ld_structured_degrade(chat, state, live, visible, fres.code,
                                                        status=status)):
                live["ck_seq"] = seq
                self._ld_stream_put(key, live)
                _context.note_frame_ok()
                return True
        seq += 1
        # ⚠️ V4.8（用户反馈）：structured 卡片**不渲染 `⏳ 正在生成…` 占位符** ——
        # 首个 delta 之前正文元素留空即可（占位符会在「模型还在想」的十几秒里一直杵着，
        # 用户明确说丑、且对标插件不这么做）。
        answer_text = visible or " "
        wrote = await self._ld_ck_write(card_id, _cards.CARDKIT_ANSWER_ID, answer_text, seq)
        if not wrote.ok and wrote.code in _CARD_DEATH_CODES:
            # 审计 A 高-4：正文（提交点）拿到卡级死法时必须**同卡 DEGRADE** —— 旧写法直接
            # `_ld_stream_fail` 掉 native，用户从卡片掉成纯文本、而卡还冻在流式态。
            if await self._ld_structured_degrade(chat, state, live, visible, wrote.code,
                                                  status=status):
                live["ck_seq"] = seq
                self._ld_stream_put(key, live)
                _context.note_frame_ok()
                return True
        if not wrote.ok:
            live["ck_seq"] = seq
            self._ld_stream_put(key, live)
            return self._ld_stream_fail("structured 正文写入失败")
        if finalize:
            # V2 修复：先 cancel 心跳，再发终态 patch，避免 tick 在 patch 后落回 processing 面板。
            self._ld_heartbeat_cancel(key)
            # ⚠️ **不摘面板**（与终审 A 的建议相反，理由记在 `_panel_has_data` 的 docstring 与
            # `docs/internal/audits/v0.7.2/audit-round1.md` 第七节）：回合卡的面板是**状态色的唯一载体**
            # （`card_status_header` 默认关）⇒ 没有过程数据时也要留住它，否则「状态改了、卡片没变」。
            final_card = _cards.apply_text_profile(_cardview.entity_skeleton(view),
                                                   _cfg_raw("text_profile"))
            final_card["config"]["streaming_mode"] = False
            updated = await self._ld_update_card(
                chat, str(state.get("message_id") or ""), final_card)
            if updated is None or not getattr(updated, "success", False):
                logger.warning("[larkdeck] structured 收尾整卡 patch 未成功（%s）",
                               getattr(updated, "error", "unknown"))
                live["ck_seq"] = seq
                self._ld_stream_put(key, live)
                return self._ld_stream_fail("structured 收尾整卡 patch 失败")
            # V082：边界帧（面板里还有 running 工具）留一条续写登记 —— 回合还没结束，
            # 后续那条「审批后 got_done 的 send()」必须落回这张卡，而不是新开一张。
            self._ld_note_boundary_card(chat, state, status=status)
            # V084 P2（C5）：收尾按原样 pop，但暂存一份状态 —— 同一回合若继续干活，
            # 后续帧要回到**同一张卡**把页脚回写成进行中词（见 `_ld_stream_finalize`）。
            # ⚠️ 必须把这一帧用掉的 `seq` 一起带过去（否则续写帧重号 ⇒ 真机 300317）。
            self._ld_stream_finalize(key, state, chat, seq=seq)
            self._ld_hb_note_final(chat)
            _context.note_frame_ok()
            return True
        if self._ld_stream_get(key) is None:
            # `/stop` 已经把这个回合 pop 掉并重绘完了（V4.6）：这一帧的写虽然发出去了，
            # 但**绝不能**把状态插回去 —— 否则第二次 `/stop` 会把同一张卡再重画一遍
            # （审计 A 中-6 复现：`total patches 2`）。
            _context.note_frame_ok()
            return True
        live.update({"last_rendered_body": visible, "last": text, "last_at": now,
                     "ck_seq": seq, "frames": int(state.get("frames") or 0) + 1})
        if live.get("ck_degrade"):
            live["engine_stamp"] = "degraded"
            live["card_id"] = ""
            self._ld_stream_put(key, live)
            return False
        self._ld_stream_put(key, live)
        _context.note_frame_ok()
        return True

    async def _ld_stream_frame(self, text: str, *, finalize: bool, chat_id: Optional[str],
                               reply_to: Optional[str], turn_id: str) -> bool:
        chat = str(chat_id or "").strip()
        if not chat or not getattr(self, "_client", None):
            return self._ld_stream_fail("没有 chat / SDK 客户端")
        # V084（v0.7.16）C9 来源①：上游给了我们一帧 = **进展证据**（成败都算 ——
        # 写失败也说明模型确实在产出）。刷新独立字段 `activity_at`，供状态降级判据用。
        self._ld_note_activity(chat)
        key = f"{chat}:{turn_id}" if turn_id else chat
        state = self._ld_stream_get(key)
        # Design D：帧状态在本帧入口解析一次；下面所有 footer 调用都显式带上它，
        # 不再依赖 on_session_end 的排队时序（收尾缺省 completed、运行中 processing）。
        # V084：状态词走**唯一判据**（`segment_final=finalize`；理由同 structured 车道）。
        frame_status = self._ld_live_status(
            chat_id=chat, key=key, message_id=(state or {}).get("message_id"),
            segment_final=bool(finalize)) or ("processing" if not finalize else "completed")
        engine = _ld_visual_engine()  # V0：生产读取配置；V1 structured canary
        if engine == "structured" and not (state and state.get("engine_stamp") == "degraded"):
            return await self._ld_stream_frame_structured(
                text, finalize=finalize, chat_id=chat_id, reply_to=reply_to, turn_id=turn_id)
        now = time.monotonic()
        if finalize and state is not None and self._ld_body_source() == "own":
            failed_text = str(state.get("last_failed_frame") or "")
            if failed_text and failed_text == text:
                # v0.7.0 P1 / 审计 C 安全反例：core 帧确定性失败后会用**同一段
                # interim 合成文本**再发一帧 finalize=True。那段文本含未脱敏 terminal
                # 命令/args（run_turn_runner.py:210/238），不能持久化进正文。这里拒绝，
                # 让 core 走 edit_message 回落：own 模式的 interim edit 只渲 own 累积，
                # 最终 finalize edit 再用 core 权威终稿补齐全文。
                logger.info("[larkdeck] 检测到 native 帧失败后的 finalize 重发，"
                            "拒绝持久化合成帧（防止进度/密钥进正文）")
                return self._ld_stream_fail("F4 合成帧重发：拒绝持久化，交回核心 edit/send 回落")
        # 整帧渲染，**只剥掉能被证明是核心叠加的工具进度块**（R11-A7）—— 判据与
        # 「为什么这是证明而不是猜」见文件顶部那段说明。剥不出来就原样渲染（fail-open）。
        # ⚠️ 「整帧原样渲染」是 8f81b4d 的安全修复留下的口径；R11-A7 把它收紧成
        # 「按证据剥后缀」：仍然**不做任何正文归档**（不按分隔符切、不改写前缀）。
        # ⚠️ **必须把 ``finalize`` 传下去**（R11-A7 尾巴）：收尾帧是**唯一不可逆**的一帧
        # （核心对 finalize 乐观记账、不会再补发），而那一帧**通常**是纯累积正文
        # （例外：帧失败后的重发，见上面 F4 分支）。
        display = self._ld_body_text(text, chat, finalize=finalize, stream_state=state)
        # seed 帧可能早于第一个 text delta：那一刻正文桶还不存在（gen=0），
        # 随后 `on_stream_delta` 建桶 gen=1。这是**同一回合的合法首段**，必须把
        # 世代钉到这张卡上；否则会一直 fail-open 成空正文（真机 2026-09-18 实测）。
        if (state is not None and self._ld_body_source() == "own"
                and int(state.get("answer_gen") or 0) == 0):
            try:
                _gen = _panel.answer_generation(chat, require_binding=True)
            except Exception:  # pragma: no cover - 防御性
                _gen = 0
            if _gen > 0:
                state = {**state, "answer_gen": _gen}
                self._ld_stream_put(key, state)
                display = self._ld_body_text(text, chat, finalize=finalize,
                                             stream_state=state)
        # own 模式不“剥帧”，显示文本本来就来自 own 累积；strips 计数只属于 legacy 路径。
        stripped = (self._ld_body_source() != "own") and display != text
        if state is None:
            if finalize:
                # 没有活跃流可收尾：交核心回落（send/edit 会正常发出）。这是**正常路径**
                # （native 没开、或本回合首帧就没建成卡），所以不告警。
                #
                # ⚠️ **账本口径（R9 审计中-2，写死在这里以免被当成漏记）**：这一条
                # **只返回 False、不记 `note_frame_fail`**。两条纪律是分开的：
                #   * 返回值是给**核心**看的信号 —— False ⇒ 停用本回合 native、回落 edit/send
                #     （官方 fail-open 契约，不变量 2）；
                #   * 账本里的「写卡失败」记的是「**我们真的发起过一次写、而它失败了**」。
                #     这里**一次写请求都没有发出去**（没有我们的卡可收尾），把它记成「写卡失败」
                #     会让一个健康回合在用户的排障卡上显示一条失败原因 —— 而那条原因指向
                #     根本不存在的写卡动作。所以它不该进失败计数（语义见 `context.note_frame_fail`）。
                # 换句话说：**「账本失败次数」与「核心收到过几个 False」本来就不等价**，
                # 后者包含「我们按契约主动交还控制权」这一类正常返回。README 的「写卡失败」一条
                # 就是照这个口径写的；`/stop` 重绘成功后内核若再送 finalize 帧，也落在这一支。
                return False
            if self._ld_transport() == "cardkit":
                # ---- CardKit 实体卡（真打字机）：结构建实体时定死，之后只按 id 写元素 ----
                # R3 收窄版：面板是**两块**（推理 / 工具），建实体时都定死，之后只改内容。
                # V075 P2：seed 帧不读面板快照（跨钩子队列无序，避免闪上一回合工具行）；
                # 空串仍会在卡里建出 panel + panel_body + panel_tools 三个元素（结构不变），
                # 后续帧按 id 填入当前回合数据。
                panel_text, panel_tools_text = "", ""
                # ⚠️ 这里**故意**用 `_ld_footer(..., turn_card=True)` 而不是
                # `_ld_frame_footer(state)`：这一帧就是**建卡那一帧**，还没有
                # state/message_id 可用；这里只要「耗时 → 模型 → ctx」的基数页脚
                # （v0.7.2 起页脚本身已无短码）。
                made = await self._ld_ck_create(chat, answer=display, panel_text=panel_text,
                                                panel_tools_text=panel_tools_text,
                                                reply_to=reply_to)
                if made is None:
                    # 任何一步失败都交给核心回落（这是**契约**：帧失败 ⇒ 本回合改走 edit/send）
                    return self._ld_stream_fail("CardKit 建实体/发实体卡失败")
                result, card_id, card_json = made
                message_id = getattr(result, "message_id", "") or ""
                if not message_id:
                    return self._ld_stream_fail("CardKit 建卡成功但没拿到 message_id")
                self._ld_track(message_id, chat)
                self._ld_stream_put(key, {"message_id": message_id, "chat_id": chat,
                                          "t0": now, "last": text, "last_at": now,
                                          "frames": 0, "skipped": 0,
                                          # R11-A7：seed 帧也可能剥（卡建起来之前就已经跑过工具）
                                          "strips": 1 if stripped else 0,
                                          "card_id": card_id, "ck_seq": 0,
                                          # 结构在这一刻定死：**卡里到底有哪些元素**记进状态，
                                          # 后续每一帧只写这里面的 id（写不在卡里的 id 会得
                                          # 300313，整帧失败）。这是 R1 的元素表，R2 往里加
                                          # 页脚/状态元素、R3 加面板子元素都靠它。
                                          # 元素表 = **这张卡里真有**的 id（从卡 JSON 抽出来，
                                          # 不是另读一遍配置算的）⇒ 结构分叉在构造上不可能
                                          "ck_elems": _ck_elems_from_card(card_json),
                                          # R7：建卡时的 summary 已经是「⏳ 正在生成…」，
                                          # 所以这里把「上次预览」记成**刚刚**——第一帧不必再写一次
                                          # （限频窗口到点后才更新成真实进展）
                                          "ck_summary_at": now,
                                          "ck_summary": _cards.summary_text(display),
                                          # R4：这一张卡显示的是累积全文里的哪一段
                                          # （`text[ck_offset:]`）。第一张卡从 0 开始。
                                          "ck_offset": 0,
                                          # 这一回合已经**封掉**的卡（按顺序）—— 卡链的唯一记录
                                          "ck_cards": [],
                                          # v0.7.0 P1：/stop 重绘只读「这张卡实际写出的正文」；
                                          # 绑定漂移校验用建卡时的 session_id。
                                          "session_id": _panel.bound_session_id(chat) or "",
                                          "turn_id": str(turn_id or ""),
                                          "answer_gen": _panel.answer_generation(
                                              chat, require_binding=True),
                                          "last_rendered_body": display,
                                          "last_failed_frame": ""})
                # ⚠️ **这一笔必须留在帧路径里**（R9 审计高-1 的另一半）：cardkit 的 seed 帧
                # 是 `cardkit.v1.card.create` + `im.v1.message.create/reply` **两次网络调用**，
                # 走的是 `_ld_write_with_retry` **而不是** `_ld_send_card` ⇒ 没有任何底层收口点
                # 能替它记账。撤掉它 ⇒ 默认传输（cardkit）下这一帧等于没发生。
                # 口径仍是「**帧**数」：两次网络调用算**一帧**（否则同一件事两处计数，
                # 详见 `context.note_frame_ok` 的说明与 README 的「写卡帧数」一条）。
                _context.note_frame_ok()      # R9：建实体 + 发实体卡 = 这一帧真的有东西发出去了
                return True
            # ⚠️ 同理（见上面 CardKit 那处）：**建卡那一帧**还没有 id/state ⇒ 直接算
            # 基数页脚（v0.7.2 起页脚无短码；Design D 显式传 turn_card=True）。
            # V075 P2：patch seed 不读面板快照（panel 结构可后加，首帧整卡时再画当前数据）。
            card = self._ld_build_card(display, streaming=True,
                                       panel=None,
                                       footer=self._ld_footer(chat_id=chat, started=now, turn_card=True))
            result = await self._ld_send_card(chat, card, reply_to=reply_to)
            if result is None or not getattr(result, "success", False):
                return self._ld_stream_fail(
                    f"建卡失败（{getattr(result, 'error', 'unknown')}）")
            message_id = getattr(result, "message_id", "") or ""
            if not message_id:
                return self._ld_stream_fail("建卡成功但没拿到 message_id")
            self._ld_track(message_id, chat)
            self._ld_stream_put(key, {"message_id": message_id, "chat_id": chat,
                                      "t0": now, "last": text, "last_at": now,
                                      "frames": 0, "skipped": 0,
                                      "strips": 1 if stripped else 0,
                                      "session_id": _panel.bound_session_id(chat) or "",
                                      "turn_id": str(turn_id or ""),
                                      "answer_gen": _panel.answer_generation(
                                          chat, require_binding=True),
                                      "last_rendered_body": display,
                                      "last_failed_frame": ""})
            # ⚠️ 这里**不再**记一笔：首发建卡发出去的正是 `_ld_send_card`，账本已经在
            # 那个底层收口点记过了（R9 审计中-1 的修法）。**一次写只记一笔**必须由构造保证，
            # 不能靠「记得别在调用方也写一遍」—— 那种纪律在下一个调用点就会静默失守
            # （同一件事两处真相，见 docs/internal/lessons.md 推论 13）。
            return True
        message_id = state["message_id"]
        if finalize:
            # R6a：收尾帧做 markdown 卫生（删游离 `**` + H1–H3 降级 + **同口径字节闸门**）。
            # 为什么不能每帧做：流式帧的文本必须是**前缀链**（上游按「最后一次成功发出的
            # 帧文本是可见前缀」记账），中间帧改写会让前缀链断掉 ⇒ 回答被重发一遍。
            # 收尾帧之后不再有帧，所以在这里改写是安全的；而且用户最终看到的就是这一帧。
            # 这条判据与 `send()` / `edit_message(finalize=True)` / `/stop` 重绘一致：
            # 四处都是「完整文本」的写入（R6a 审计中-3）。
            # R4：收尾只封**最新那张**卡，正文同样是本卡那一段；封掉的那几张保持原样。
            # ⚠️ 卫生必须作用在**这一段**（切片之后）而不是累积全文：改写可能让前后长度不等
            # （每个降级标题 −1~+2 字节），那时 `ck_offset` 就不再是切点 ⇒ 两张卡的接缝处
            # 会凭空吞掉/重复几个字符。切片之后的这一段本身就是**完整文本**（R4 的切点只在
            # 行首、且避开代码区），所以它满足「只在完整文本上做卫生」这个判据。
            tail_offset = int(state.get("ck_offset") or 0)
            if self._ld_body_source() == "own" and tail_offset > len(display):
                # core 权威终稿可被 `_adopt_final_text` 整体替换成更短文本；卡链旧 offset
                # 若落在新终稿之外，继续切会得到空串 ⇒ 终稿字节丢失。own 模式回退整段。
                tail_offset = 0
            tail_visible = _sanitize_for_send(display[tail_offset:])
            card = self._ld_build_card(tail_visible or " ", streaming=False,
                                       panel=self._ld_panel(chat, report_empty=True),
                                       footer=self._ld_frame_footer(
                                           {**state, "status": frame_status}))
            result = await self._ld_update_card(chat, message_id, card)
            if result is None or not getattr(result, "success", False):
                return self._ld_stream_fail(
                    f"收尾帧失败（{getattr(result, 'error', 'unknown')}）")
            # V082：与 structured 同一口径 —— 边界帧（还有 running 工具）留续写登记。
            self._ld_note_boundary_card(chat, state, status=frame_status)
            # V084 P2（C5）：与 structured 车道同一口径（收尾 pop + 暂存，见上）。
            self._ld_stream_finalize(key, state, chat)
            self._ld_hb_note_final(chat)
            # 能走到这一行 = 本回合 native 全程可用。这是**自证**：帧一旦失败，内核会
            # 关掉本回合的 native 并改走 send/edit，**不会再发 finalize 帧**（见
            # _TRANSIENT_CODES 的说明）—— 所以这行日志本身就是「native 还在工作」的证据，
            # 也是发现「悄悄退回纯文本」的唯一线索（docs/internal/lessons.md 推论 1）。
            logger.info("[larkdeck] native 流式收尾：更新 %d 帧（跳过 %d 帧）",
                        int(state.get("frames") or 0) + 1, int(state.get("skipped") or 0))
            _log_turn_selfcheck(chat, self._ld_transport(), int(state.get("frames") or 0) + 1,
                                strips=int(state.get("strips") or 0) + (1 if stripped else 0),
                                trace=_ld_trace_id(message_id))
            # 记账在 `_ld_update_card` 里（收尾就是一次整卡替换）—— 这里不再重复记。
            return True
        if text == state.get("last"):
            return True
        last_at = state.get("last_at")
        if (state.get("last") and isinstance(last_at, (int, float))
                and now - last_at < _STREAM_MIN_INTERVAL):
            # 节流窗口内的中间帧：跳过，等下个 tick（首帧不节流）
            self._ld_stream_put(key, {**state, "skipped": int(state.get("skipped") or 0) + 1})
            return True
        if stripped:
            # R11-A7：本帧**真的剥掉了**核心叠加的进度块 —— 累计进回合状态，供收尾那条
            # 自检汇总打印（真机没有读卡接口，「剥了几帧」是正文净化生效的唯一凭据）。
            # 放在节流早返回**之后**：被节流跳过的帧什么都没渲染，也就没有「剥」这回事。
            state = {**state, "strips": int(state.get("strips") or 0) + 1}
        # ⚠️ 「这个回合要不要走元素通道」的判据**只有一个**：`card_id` 在不在。降级时帧路径会把
        # `card_id` 清成空串（见下面的 `DEGRADE` 分支）—— 以前这里还额外查了一次 `ck_degrade`，
        # 那是**同一件事的第二处机制**：变异证明它是死代码（把这一查去掉，门禁全绿）。
        # `ck_degrade` 现在只承担一件事：**记住降级的原因**（供日志/summary/后续阶段读）。
        # R4：本卡那一段（`text[ck_offset:]`）—— **两条车道**（元素写 / 整卡 patch）都用它，
        # 所以算在分支之前。patch 传输没有切卡（`ck_offset` 缺省 0）⇒ `visible is display`。
        offset = int(state.get("ck_offset") or 0)
        visible = display[offset:]
        card_id = str(state.get("card_id") or "")
        if card_id:
            # ---- CardKit：本实现只写元素内容（**不做整卡替换** —— 那会关闭流式会话。
            # 元素级/批量接口其实可以在流式期间用，见 docs/internal/plans/plan-6-effects.md 的「重大更正」）----
            # **正文的容量闸门**（口径与建实体那两道墙同源）：这里量的是**要写进元素的那一段**，
            # 单位必须是 **JSON 转义后的字节**，不是原始 utf-8 —— 飞书拒的是**整卡 JSON**，而
            # `"` `\` `\n` 在 JSON 里会翻倍。R1 审计实测：正文 `"\n"*100000 + "a"*27000`
            # 原始 127000 字节（本地闸门放行），真实卡片 JSON 是 **227291 字节** ⇒ 必被拒 ⇒
            # 帧失败 ⇒ 上游补 finalize + `_first_send` ⇒ **DM 两张卡**。
            #
            # ---- R4 卡链：本卡装不下这一段 ⇒ **封旧卡 + 开新卡**，正文只写新卡那一段 ----
            # ⚠️ **账本口径（R9 收口时核过，别以为这里漏记）**：切卡这一帧会做**两次写**
            # （封旧卡 `_ld_update_card` + 建新实体并发出 `_ld_ck_create`），而账本口径是
            # 「**帧**真的有写出」，所以这一帧只 +1（由 `_ld_update_card` 记那一笔；
            # `_ld_ck_create` 是替本帧建下一张卡的载体，不再单独记 —— 与 seed 帧同一条规矩）。
            # 切卡本身**没有独立用例**（要造 4 万字以上的帧），所以这里只留口径、不留断言；
            # 想钉它得先有一个「真跑切卡」的用例，别拿这条注释当已验证。
            # 触发阈值比硬上限保守（`_CK_SPLIT_SEAL_AT` = 硬上限的一半）：留出「（续下一条）」
            # 那行、以及新卡要一次装下剩余整段的余量。切完仍可能超上限（说明这一帧的增量太大、
            # 单张新卡也装不下）⇒ 下面那道闸门会用**硬上限**再判一次。
            if _card_body_bytes(visible) > _CK_SPLIT_SEAL_AT:
                split_state = await self._ld_ck_split(chat, display, state, offset, reply_to, now)
                if split_state is None:
                    # 切不开 ⇒ 这一帧只能回落。**字节数照旧打出来**（运维第一眼要的就是数字），
                    # 复用另一条闸门的那句日志（同一件事：正文超过单卡能装下的量）。
                    _log_ck_over_budget_once(_card_body_bytes(visible))
                    return self._ld_stream_fail("正文超过单卡硬上限且这一帧切不出新卡")
                state = split_state
                self._ld_stream_put(key, state)
                offset = int(state.get("ck_offset") or 0)
                visible = display[offset:]
                state = {**state, "last_rendered_body": visible,
                         "session_id": state.get("session_id") or ""}
                self._ld_stream_put(key, state)
                card_id = str(state.get("card_id") or "")
            # ⚠️ 这里**曾经**还有一道 `_card_body_bytes(visible) > 硬上限 ⇒ fail-open` 的闸门。
            # R4 起它是**死代码**：上面那条切卡判据已经把两种情况都收口了 ——
            #   * `visible` 没超封卡阈值（≤ 硬上限 × 0.5）⇒ 不可能超硬上限；
            #   * 超了 ⇒ 要么切卡成功（新卡的 `visible` ≤ 尾巴预算 = 硬上限 × 0.9），
            #     要么切不开 ⇒ 在那条分支里就 fail-open 了。
            # 也就是说 `body_bytes` 永远是 ≤ 0.9 × 硬上限 ⇒ 这条件恒假。
            # 留着它的代价不是「多一行」，而是**它会骗过变异验证器**：R8 收口那一轮实测
            # `CK23`（把闸门拆掉）在整棵树上 🟢 —— 「撤掉修复必须变红」这条纪律对死代码无解。
            # 所以**删掉**，并把那条变异重新对准**真正**的那道闸门（切不开时的早返回）。
            #
            # ⚠️ 2026-09-14 二次教训：这段死代码**回来过一次** —— R9 收口的补丁重基在更早的
            # `e081d89` 上（那时它还在），`git apply --3way` 把这一区域判给了「theirs」，
            # 于是 f32e4ae 的删除被**静默回滚**，而四门禁与 `-k R9` 全绿（只有全量跑才发现
            # `CK23` 又变绿）。所以：**三方合并之后必须重跑全量变异**，而且删死代码这件事
            # 本身要靠「那条变异得是红的」来守卫。
            elems = self._ld_ck_elems(state)
            dead = state.get("ck_dead")
            dead = dead if isinstance(dead, set) else set()
            # 写失败的装饰元素后续不再尝试（省配额、也不再刷日志）
            live_elems = [e for e in elems if e not in dead]
            # ⚠️ 正文写的是**本卡那一段**（`visible`），不是累积全文 —— 写全文会让新卡把
            # 已经封掉的那几段**重放一遍**（R4 最大的观感坑，变异 `R4-1` 钉住）。
            # 装饰（面板/页脚）与预览（summary）照旧用整回合的语义。
            # ⚠️ 面板那两块**按关键字**传：`_ck_plan` 的第 3 个位置参数是**元素表**，
            # 用 `*parts` 展开会把工具块塞进 `elems`（实测症状：帧异常 ⇒ 整回合掉 native）。
            _panel_body, _panel_tools = self._ld_panel_parts(
                chat, report_empty=bool(finalize))
            ops = _ck_plan(visible, _panel_body, live_elems,
                           self._ld_frame_footer({**state, "status": frame_status}),
                           panel_tools_text=_panel_tools, streaming=not finalize)
            live_state = dict(state)
            ok, seq_after, failed = await self._ld_ck_apply(card_id, ops, _ck_seq(state),
                                                           live_state)
            degrade_code = int(live_state.get("ck_degrade") or 0)
            if ok and not degrade_code:
                # R7：**会话列表预览**（`card.settings`）——限频、失败只标死、绝不影响这一帧
                seq_after, summary_extra = await self._ld_ck_maybe_summary(
                    card_id, display, live_state, seq_after, now)
                # `live_state` 里带着装饰失败时标下的 `ck_dead`，所以这里用它的并集
                self._ld_stream_put(key, {**live_state, "ck_dead": live_state.get("ck_dead") or set(),
                                          # 装饰的「已写成功」记账（未变化不重写的判据）
                                          "ck_decor": live_state.get("ck_decor") or {},
                                          "last_rendered_body": visible,
                                          "session_id": state.get("session_id") or "",
                                          "last": text, "last_at": now,
                                          "ck_seq": seq_after,
                                          "frames": int(state.get("frames") or 0) + 1,
                                          **summary_extra})
                # ⚠️ **这一笔必须留在帧路径里**（R9 审计高-1）：这条分支每帧只写 `card_element.content`
                # + 可选的装饰 `batch_update`，**不经过** `_ld_send_card` / `_ld_update_card` ——
                # 也就是说默认传输（cardkit）的真机主路径上，账本的自证只靠这一行。
                # 撤掉它 ⇒ `/larkdeck status` 永远说「最近写卡：无记录 · 累计 0 次」，
                # 而用户眼前正躺着一张逐字往外冒的卡（审计的 X3/X13 变异：四门禁全绿）。
                # 判据是「这一帧真的写出去了」：装饰没变、只写了正文也算（正文就是写出去的东西）。
                _context.note_frame_ok()          # R9：元素通道这一帧真的写出去了
                return True
            if ok and degrade_code:
                # 这一帧**正文写成功了**，但同一帧的装饰批量拿到了卡级死法（会话是在两次调用
                # 之间被关掉的）。这一帧算成功，但**降级决定必须落进状态**：否则下一帧又去写
                # 一个已经关掉的会话（R5 审计高-1 的另一半：决定写进 `live_state`、却在成功
                # 分支被丢掉）。同时清 `card_id`，让后续帧走 patch。
                _log_ck_degrade_once(degrade_code)
                live_state["last_rendered_body"] = visible
                live_state["session_id"] = state.get("session_id") or ""
                self._ld_stream_put(key, {**live_state, "ck_degrade": degrade_code, "card_id": "",
                                          "last": text, "last_at": now, "ck_seq": seq_after,
                                          "frames": int(state.get("frames") or 0) + 1})
                # 正文元素**已经写成功**（`ok` 为真），所以这一帧确实有东西到了飞书；
                # 装饰批量拿到的卡级死法只把「后续走哪条通道」改了，不改变「这一帧写出去了」。
                _context.note_frame_ok()          # R9：正文元素写成功、降级决定已落地
                return True
            if degrade_code:
                # ── `DEGRADE`：元素通道死了，但**消息还在** ⇒ 用 `message.patch` 把同一张卡
                # 换成普通卡继续写（真机实测 patch 能覆盖实体卡消息，`--lanes`）。
                # 为什么值得为它写一条车道：不降级就是「本帧失败 ⇒ 内核停用本回合 native ⇒
                # 用户后面看到纯文本」，而这里完全可以保住卡片（只是没有逐字打字机）。
                # **绝不另建卡**：patch 打在原 message_id 上，DM 里始终只有一张卡。
                # ⚠️ 状态从 `live_state` 出发（不是旧 `state`）：本帧算出来的 `ck_dead`/`ck_decor`
                # 不能被降级分支悄悄丢掉 —— 「同一件事两处真相」是本项目最怕的形态（审计低-5）。
                _log_ck_degrade_once(degrade_code)
                # ⚠️ 降级后写的也是**本卡那一段**（同 R4：写全文会把封掉的几段重放一遍）
                card = self._ld_build_card(visible, streaming=True,
                                           panel=self._ld_panel(chat),
                                           footer=self._ld_frame_footer(
                                               {**state, "status": frame_status}))
                result = await self._ld_update_card(chat, message_id, card)
                if result is None or not getattr(result, "success", False):
                    self._ld_stream_put(key, {**live_state, "ck_degrade": degrade_code,
                                              "card_id": "", "ck_seq": seq_after})
                    return self._ld_stream_fail(
                        f"降级到 patch 后仍然失败（{getattr(result, 'error', 'unknown')}）")
                self._ld_stream_put(key, {**live_state, "ck_degrade": degrade_code, "card_id": "",
                                          "ck_seq": seq_after, "last": text, "last_at": now,
                                          "last_rendered_body": visible,
                                          "session_id": state.get("session_id") or "",
                                          "frames": int(state.get("frames") or 0) + 1})
                # 记账在 `_ld_update_card` 里（降级这一帧就是一次整卡 patch）—— 不再重复记。
                return True
            # 失败：**只把序号推进**（绝不回退，见 `_ld_ck_apply` 的说明），
            # 不动 `last`/`last_at`/`frames` —— 让下一帧还能把同一段文本重试一次。
            #
            # ⚠️ **必须从 `live_state` 出发**（R11-B3）：`_ld_ck_apply` 会把这一帧算出来的
            # 结论写进它（`ck_dead` / `ck_decor` / 将来的新键），从旧 `state` 出发就等于
            # **只保留了我们记得手动抄过来的那三个** —— 以后任何人在 `_ld_ck_apply` 里新写
            # 一个键，都会在「正文失败」这一支上**静默消失**，而且没有任何门禁看得见
            # （同一件事两处真相的又一个形态，见 docs/internal/lessons.md 推论 13）。
            # 下面三行是**点名保留旧值**，不是「拷贝恰好没被改」：读者一眼能看出这一帧的意图。
            self._ld_stream_put(key, {**live_state,
                                      "last": state.get("last", ""),
                                      "last_at": state.get("last_at"),
                                      "frames": int(state.get("frames") or 0),
                                      "ck_dead": live_state.get("ck_dead") or set(),
                                      # 装饰**在正文之前写**，正文失败时装饰可能已经写成功 ⇒
                                      # 记账要跟着走，否则下一帧会把没变的装饰重写一遍
                                      "ck_decor": live_state.get("ck_decor") or {},
                                      "ck_seq": seq_after})
            if failed is not None and failed.role == _CK_ROLE_PANEL:
                # 这一条必须**单独留痕**：正文已经写成功了，面板失败意味着那张卡
                # 会停在「正文新、面板旧」的半更新态 —— 而唯一判据就是这次返回码。
                _log_ck_panel_write_failed_once()
            return self._ld_stream_fail(
                failed.fail_reason() if failed else "CardKit 写元素失败（没有可写的元素）",
                code=(failed.code if failed else None))
        # ⚠️ 这条车道（patch 传输 / 降级之后）同样只写**本卡那一段**：写整段会让降级后的卡
        # 把已经封掉的几段重放一遍（与元素车道同一条纪律）。
        card = self._ld_build_card(visible, streaming=True,
                                   panel=self._ld_panel(chat, report_empty=bool(finalize)),
                                   footer=self._ld_frame_footer(
                                       {**state, "status": frame_status}))
        result = await self._ld_update_card(chat, message_id, card)
        if result is None or not getattr(result, "success", False):
            return self._ld_stream_fail(
                f"帧更新失败（{getattr(result, 'error', 'unknown')}）",
                code=getattr(result, "code", None))
        self._ld_stream_put(key, {**state, "last": text, "last_at": now,
                                  "last_rendered_body": visible,
                                  "session_id": state.get("session_id") or "",
                                  "frames": int(state.get("frames") or 0) + 1})
        # 记账在 `_ld_update_card` 里（patch 传输每帧一次整卡替换）—— 不再重复记。
        return True

    def _ld_stream_fail(self, reason: str, code: Any = None) -> bool:
        """一帧失败：**必须留下日志**，然后返回 False 让内核回落。

        为什么不能只是 ``return False``：失败会让内核**关掉本回合的 native 流式**，
        之后输出改走 ``send()``（可能变成多条纯文本消息）—— 而这是**静默**的，
        用户在飞书那侧只会觉得「卡片怎么变成一条条消息了」。限流：同一进程 30 秒一条，
        既留痕又不刷屏。
        """
        # R9：失败**每一次都记**（不跟着日志限流）—— 用户问「刚才那回合为什么掉成纯文本」时，
        # 卡片要答得出原因；日志只有 30 秒一条，且用户看不到日志。
        _context.note_frame_fail(reason)
        # R11-C2：同一个收口点顺手记两条**用户看不见但排障必须知道**的事 ——
        # ① 非零响应码（→ `/larkdeck status` 的错误码 top-N）；
        # ② 「本回合卡片车道被放弃」（→ 掉回纯文本的用户可见次数）。
        # 挂在**这一个**收口点，是因为它正是「帧失败」被记录的地方（12 个调用点共用），
        # 不在这里记就得在 12 处各记一遍 —— 那是「同一件事两处真相」的标准入口。
        _context.note_response_code(code)
        _context.note_plaintext_fallback(reason)
        # A3：失败收口也打一条自检汇总 —— 停在失败上的回合同样要能判定「面板/页脚有没有内容」
        # `strips=-1` 与 `frames=-1` 同义：这条路**没有正文净化可言**（帧没写出去）。
        _log_turn_selfcheck("", self._ld_transport(), -1, strips=-1)
        now = time.monotonic()
        # 限流状态挂在**函数对象**上（不是 self）：本方法同名于类属性，裸名字在方法体里
        # 不在作用域内，必须经类名取 —— 写成 ``getattr(_ld_stream_fail, ...)`` 会
        # NameError（第一次跑就撞上了）。
        if now - getattr(LarkDeckMixin._ld_stream_fail, "_at", 0.0) >= 30.0:
            LarkDeckMixin._ld_stream_fail._at = now  # type: ignore[attr-defined]
            logger.warning("[larkdeck] native 流式帧失败（%s）—— 本回合 native 将被内核停用，"
                           "后续输出回落 send/edit（可能变成多条纯文本）", reason)
        # V2 修复：失败退出必须停掉本回合心跳，否则终态后仍会每 3s 写卡。
        self._ld_heartbeat_cancel_all()
        return False

    def _ld_stream_get(self, key: str) -> Optional[Dict[str, Any]]:
        """读回合状态（**顺带刷新活跃度**）。

        ⚠️ 活跃度用**独立字段** `alive_at`，不复用 `last_at`：后者是**帧节流**用的
        （`now - last_at < _STREAM_MIN_INTERVAL`），拿它当存活判据会让「节流跳过的帧」看起来
        像「这个回合死了」（R5 审计的低-6）。刷新在这里做，是为了让「查过状态」也算活动，
        与 `_ld_state` 那边 `_ld_known` 的行为对称。
        """
        with self._ld_lock:
            state = self._ld_streams.get(key)
            if state:
                state["alive_at"] = time.monotonic()
                return dict(state)
            return None

    def _ld_stream_put(self, key: str, state: Dict[str, Any]) -> None:
        with self._ld_lock:
            if len(self._ld_streams) >= _MAX_STREAMS and key not in self._ld_streams:
                # ⚠️ 只淘汰**真正泄漏**的流，**绝不按「最近活动」淘汰**。
                # 理由：`last_at` 只在有正文帧时推进，而一个跑十分钟工具的回合期间
                # 只有 panel 在变、`_ld_stream_put` 根本不被调用 —— 那种流看起来
                # 「很陈旧」，实际正活跃。踢掉它，下一帧就会因为查不到状态而
                # **另发一张新卡**（重复卡 + 老卡永久停在流式态），正是这里要防的事。
                # 所以阈值取**小时级**，专门收核心没发 finalize 的泄漏回合。
                # 存活判据是 `alive_at`（每次 get/put 都刷新），**不是** `last_at`
                # （后者只在成功写帧时推进，且被帧节流读 —— 拿它当存活判据会误踢活跃回合，
                # R5 审计低-6）。
                now = time.monotonic()
                stale = [
                    other for other, value in self._ld_streams.items()
                    if now - float(value.get("alive_at") or value.get("last_at")
                                   or value.get("t0") or 0.0)
                    > _STREAM_LEAK_SECONDS
                ]
                for other in stale[: max(1, _MAX_STREAMS // 4)]:
                    self._ld_streams.pop(other, None)
                    self._ld_card_lock_drop(other)
                if len(self._ld_streams) >= _MAX_STREAMS:
                    # 一个都没到泄漏阈值 = 真的并发了很多活跃回合。软超限：照常插入、
                    # 只告警（宁可多留状态，也不能踢活跃流造重复卡）；硬上限兜底内存。
                    if len(self._ld_streams) >= _MAX_STREAMS * _STREAM_HARD_CAP_FACTOR:
                        oldest = sorted(self._ld_streams.items(),
                                        key=lambda kv: kv[1].get("alive_at",
                                                                 kv[1].get("last_at",
                                                                           kv[1].get("t0", 0.0))))
                        for other, _ in oldest[: max(1, _MAX_STREAMS // 4)]:
                            self._ld_streams.pop(other, None)
                            self._ld_card_lock_drop(other)
                        logger.error("[larkdeck] 并发流已达硬上限 %d，被迫淘汰最旧的回合"
                                     "（可能有回合的卡片停在流式态）",
                                     _MAX_STREAMS * _STREAM_HARD_CAP_FACTOR)
                    else:
                        logger.warning("[larkdeck] 并发流超过软上限 %d 且无可回收的泄漏流"
                                       "（活跃回合不淘汰，仅告警）", _MAX_STREAMS)
            # 每次写入都盖一次活跃度戳（`alive_at` 与帧节流的 `last_at` 是两件事）
            state.setdefault("alive_at", time.monotonic())
            state["alive_at"] = time.monotonic()
            self._ld_streams[key] = state

    def _ld_card_lock_drop(self, key: str) -> None:
        """丢掉某个回合的写锁（回合结束/被淘汰时调用）。

        ⚠️ **仍被持有的锁不摘**（V4.6，审计 A 中-6 实测）：`/stop` 与在飞帧重叠时，
        旧实现把 table 里的锁摘掉 ⇒ 下一次 `_ld_card_lock(key)` 返回**另一把**新锁，
        而旧锁还在被帧路径持有 ⇒ 同一回合出现两个持有者，锁的全部保证当场失效
        （审计复现：`old locked True / new locked False`，随后状态被复活、卡被重画两次）。
        """
        locks = getattr(self, "_ld_card_locks", None)
        if not isinstance(locks, dict):
            return
        lock = locks.get(str(key))
        if lock is None or getattr(lock, "locked", lambda: False)():
            return
        locks.pop(str(key), None)

    def _ld_stream_pop(self, key: str) -> None:
        with self._ld_lock:
            self._ld_streams.pop(key, None)
        # 回合结束 ⇒ 丢掉这一回合的写锁（锁对象若正被持有，`async with` 仍会正常释放它，
        # 只是从锁表里摘掉：下一回合重建一把新的，绝不与旧回合共用）。
        self._ld_card_lock_drop(key)

    def _ld_stream_finalize(self, key: str, state: Dict[str, Any], chat: str, *,
                            seq: Optional[int] = None) -> None:
        """V084 P2（C5）：收尾按原样 pop，但把状态**暂存**一份，供同回合续写回到原卡。

        为什么（B′ 路实测）：收尾帧乐观写了 ✅ 之后，同一回合**可能继续干活**（审批后
        got_done 的 send、工具回调迟到等）。状态一旦丢干净，后续帧只能另开一张新卡，
        那张写着 ✅ 的旧卡**永远不会自纠** —— 正是用户抱怨的"显示已完成但其实还在跑"。

        口径（刻意做窄）：**既有行为一律不变** —— `_ld_streams` 里照样立刻消失
        （所以心跳收工、`/stop` 不会把已完成的卡染成中止色、泄漏回收口径不动），
        只是把那份状态挪进 `_ld_finalized` 暂存；同一 key 的后续帧
        （见 `_ld_resume_finalized_stream`）把它放回去，帧就写在**同一张卡**上。
        """
        self._ld_stream_pop(key)
        self._ld_forget(str(state.get("message_id") or ""))
        live_state = dict(state)
        if seq is not None:
            # ⚠️ **收尾帧用掉的序号必须落账**（`_ld_stream_finalize` 存在的第二个理由）：
            # 非收尾帧在成功路径上都会 `live["ck_seq"] = seq` 落账（见
            # `_ld_stream_frame_structured_locked` 末尾），只有收尾帧以前不需要 —— 因为
            # 状态马上就丢了。现在状态要留给续写，若带着**旧号**回去，续写帧就会从旧号
            # 开始写、与收尾帧已用过的号重复 ⇒ 飞书 `300317 sequence number compare
            # failed` ⇒ 被误判成卡级死法。这条**假 CardKit 测不出来**（假实现不校验序号
            # 单调性），只能靠账本断言钉住（用例 ⑲）。
            live_state["ck_seq"] = int(seq)
        # ⚠️ **收尾已经把整卡 patch 成非流式**（`streaming_mode=False`，见 structured 收尾
        # 分支），而同仓多处真机结论写死："整卡 patch 之后再写元素得 `300309`"。所以续写
        # **必须走整卡 patch 车道**：这里主动标 `degraded`，帧路径据此绕开元素车道，
        # 不必先撞一次 300309 再靠 `_ld_structured_degrade` 兜（审计 B 的 B-3 实测：不标
        # 就会吃一次 300309 + 强制降级 + 日志噪声）。
        live_state["engine_stamp"] = "degraded"
        # ⚠️ **必须同时清 `card_id`**（审计 B 第二遍实测：只标 degraded **不够**）：
        # 帧路径"元素车道 vs 整卡 patch"的**唯一**判据是 `card_id 在不在`
        # （`_ld_stream_frame` 里 `card_id = str(state.get("card_id") or "")` + `if card_id:`），
        # 而 `engine_stamp="degraded"` 只负责把 structured 外壳换成 legacy 车道 —— legacy
        # 照样按 `card_id` 去写元素，于是续写帧**仍然先吃一次 300309** 再降级。
        # 清掉 card_id 后实测：元素写 0 次、整卡 patch 1 次、`ck_degrade` 为 None。
        live_state.pop("card_id", None)
        # ⚠️ **页脚整串去重的账本必须作废**：收尾写的是「✅ 已完成」，续写要写进行中词 ——
        # 若带着收尾前那份 `ck_footer`（很可能就是同一个进行中词）回去，续写帧会认为
        # "整串没变"而**跳过写**，卡片就永远停在 ✅ —— 正是 M5 要修的病（审计 B 的 B-2）。
        live_state.pop("ck_footer", None)
        live_state.pop("ck_footer_missing", None)
        now = time.monotonic()
        with self._ld_lock:
            self._ld_finalized[key] = {"state": live_state, "at": now}
            # 有界 + TTL：先丢过期的，再丢最旧的（防止长跑进程里越攒越多）。
            for other, entry in list(self._ld_finalized.items()):
                if now - float(entry.get("at") or 0.0) > _STREAM_FINALIZED_TTL_S:
                    self._ld_finalized.pop(other, None)
            while len(self._ld_finalized) > _MAX_FINALIZED:
                oldest = min(self._ld_finalized.items(),
                             key=lambda kv: kv[1].get("at", 0.0))[0]
                self._ld_finalized.pop(oldest, None)

    def _ld_resume_finalized_stream(self, chat_id: str, turn_id: str) -> bool:
        """V084 P2（C5）：同一回合又来帧 ⇒ 把暂存的收尾卡状态放回去，回到**原卡**上写。

        返回是否真的恢复了（调用方只用来留痕，不改变写路径）。

        ⚠️ 两条来自审计 B 的硬约束（都是**真机才炸**、假 CardKit 测不出来的）：
        ① 暂存状态必须带 `engine_stamp="degraded"` —— 收尾整卡 patch 已把卡变成非流式，
           续写若走元素车道必得 `300309`；标 degraded 后帧路径直接走整卡 patch 车道。
        ② **不重启心跳** —— degraded 状态下 tick 立刻 `"stop"`，重启只是起一个马上自杀的
           任务，还会留下"页脚耗时继续跳"这种做不到的承诺。
        """
        chat = str(chat_id or "").strip()
        turn = str(turn_id or "").strip()
        if not chat or not turn:
            # ⚠️ **没有 turn_id 时绝不恢复**（审计 B 实测的反例）：key 会退化成 `chat`，
            # 那是"一个 chat 一个 key"的旧口径 —— 此时**无法区分**"同一回合继续"与
            # "新回合开始"，贸然恢复会把新回合的正文写进上一回合的旧卡
            # （实测：`create` 仍是 1、message_id 复用、正文写成空格）。
            # 有 turn_id 时 key 天然按回合隔离，恢复才是安全的。
            return False
        # ⚠️ key 的形状必须与**暂存时**（`_ld_stream_finalize` 的调用方算出来的 key）
        # 完全一致：收尾那边是 `f"{chat}:{turn_id}" if turn_id else chat`。走到这里
        # `turn` 必非空，所以两种写法等价 —— 但保留原形状，好让"去掉 `not turn` 守卫"
        # 这个变异**真的**能复现串回合（否则 key 变成 `chat:`、压根匹配不上暂存键，
        # 变异会变成空真：审计 B 反例的变异第一版就是栽在这里）。
        key = f"{chat}:{turn_id}" if turn_id else chat
        now = time.monotonic()
        with self._ld_lock:
            entry = self._ld_finalized.pop(key, None)
        if not isinstance(entry, dict):
            return False
        if now - float(entry.get("at") or 0.0) > _STREAM_FINALIZED_TTL_S:
            return False          # 太旧：当新回合处理（宁可不恢复，也不串旧卡）
        state = entry.get("state")
        if not isinstance(state, dict) or not state.get("message_id"):
            return False
        # 打一个"我是从收尾句柄恢复出来的"标记：续写帧一旦失败，调用方要能凭它把
        # 这份状态弹掉（否则它既不是活跃回合、又留在 `_ld_streams` 里 ⇒ `/stop` 会把
        # 那张**已经写着 ✅ 的卡**重绘成中止色，见 `_ld_unresume_finalized`）。
        self._ld_stream_put(key, {**state, "ck_resumed_from_final": True})
        # ⚠️ **不重启心跳**（审计 B 的 B-3 结论）：收尾已经把整卡 patch 成非流式，续写只能走
        # 整卡 patch 车道（暂存状态已标 `engine_stamp="degraded"`），而心跳 tick 见 degraded
        # 立刻 `"stop"` —— 重启它等于起一个马上自杀的任务，还会让"页脚耗时继续跳"这个
        # **做不到的承诺**留在代码里。耗时会在每一帧整卡 patch 时重算并写出去。
        # 可 grep 的留痕（P3 C8 口径：固定 `key=value` 字段，值走 `_ld_log_value`
        # —— 单行无空格、最多 48 字符，足够放下 key 与 mid）。
        logger.info("[larkdeck] 收尾后同回合继续 " + " ".join(
            f"{name}={_ld_log_value(value)}" for name, value in {
                "key": key, "mid": str(state.get("message_id") or ""),
                "seq": _ck_seq(state), "status": "resumed",
                "footer": _ld_status_text(_LD_STATUS_GENERATING),
                "reason": "finalized_handle_hit",
            }.items()))
        return True

    def _ld_unresume_finalized(self, chat_id: Optional[str], turn_id: str) -> None:
        """续写帧**失败**时，把恢复出来的那份状态弹掉（审计 B 的 B-4）。

        为什么必须弹：恢复出来的状态是"**已经收尾的卡**"的副本。续写帧一旦失败，它就
        既不是活跃回合、又留在 `_ld_streams` 里 —— 而 `/stop` 的候选只从 `_ld_streams`
        取（`_ld_redraw_stopped_keys`）⇒ 会把那张**已经写着 ✅ 的卡**当成"正在跑的回合"
        重绘成中止色，直接违反"收尾行为不变"。弹掉后 `/stop` 找不到候选，与 C5 之前
        的行为一致（宁可不重绘，也不把已完成卡改成中止色）。

        只弹"确实是恢复出来的"那份（`ck_resumed_from_final`）：`ck_degrade` 的续写帧
        返回 False 但**卡片仍在被整卡 patch 维护**，那份状态必须留着。
        """
        chat = str(chat_id or "").strip()
        turn = str(turn_id or "").strip()
        if not chat or not turn:
            return
        key = f"{chat}:{turn}"
        state = self._ld_stream_get(key)
        if not isinstance(state, dict) or not state.get("ck_resumed_from_final"):
            return
        if state.get("ck_degrade"):        # 降级但还在写同一张卡 ⇒ 是活跃状态，不能弹
            return
        self._ld_stream_pop(key)

    # ------------------------------------------------- 显示 chrome（工具行是否进正文）
    def format_tool_event(self, event: Any, *, mode: str = "all",
                          preview_max_len: int = 40) -> Optional[str]:
        """**吃掉**核心的工具行（默认），还是原样交给父类渲染。

        ⚠️ **2026-09-14 实测更正：这个扩展点在 Hermes 0.21.1 的生产路径上没有被调用。**
        父类确实是这么设计的（docstring 明写「adapters without editing/rich text override to
        None」），但本版本里 `format_tool_event` 的唯一调用点是
        `gateway/stream_dispatch.py` 的 `_dispatch_tool_call`，而那个 `GatewayEventDispatcher`
        **只在测试里被构造**（全树 grep：生产侧零引用）。真机上的工具行由
        `gateway/run_turn_runner.py` 的 `_progress_build_message` 生成，native 流式下由
        `gateway/stream_consumer.py` 的 `"\n\n---\n".join((accumulated, progress))`
        **合成进同一帧** —— 所以「正文干净」这件事**不能靠这个覆盖**。

        它留着是**向前兼容的保险**：哪天核心把它接回来就自动生效（那时同一份配置语义仍然对）。
        真正的活杠杆是 :func:`_strip_core_progress` / :meth:`_ld_body_text`（R11-A7），
        两者共用 `progress_lines_in_body` 这一个配置键。

        ⚠️ 缺了不致命但要上报（`compat.DISPLAY_CHROME_ATTRS`）：父类哪天改名，这里会静默失效
        —— 那时连保险也没了，而启动自检不会说一句话。
        """
        try:
            if _cfg("progress_lines_in_body"):
                return super().format_tool_event(
                    event, mode=mode, preview_max_len=preview_max_len)
            return None
        except Exception:
            # 渲染 chrome 是**装饰**：任何异常都不许影响消息本身，静默吃掉即可
            logger.debug("[larkdeck] 工具行渲染失败，吃掉这个事件", exc_info=True)
            return None

    # ------------------------------------------------------ 即时响应观感
    def _reactions_enabled(self) -> bool:
        """「处理中」表情反应开关 —— 对应 aiduPOP README 效果 1 里的「无输入提示」。

        Hermes 默认在用户消息上打一个 Typing 表情、处理完再撤掉；在飞书上这正是这个项目的
        「输入提示」。流式卡片本身已经提供了即时反馈，所以「无提示」是即时响应观感的一部分。

        ⚠️ 实现方式是**在子类里覆盖这一个判据**，而不是让用户去改宿主的环境变量
        ``FEISHU_REACTIONS``：覆盖自己的平台实现本来就是这个插件的存在方式（不变量 1），
        而且只影响我们这个实例、随时能用配置回退。内置没有这个方法时返回 True ——
        版本差异不该被我们当成「把反应关掉」的理由。
        """
        try:
            if not _cfg("reactions"):
                return False
        except Exception:  # pragma: no cover - 防御性
            return True
        parent = getattr(super(), "_reactions_enabled", None)
        if not callable(parent):
            return True
        try:
            return bool(parent())
        except Exception:  # pragma: no cover - 防御性
            return True

    # --------------------------------------------------- 中止信号（/stop 路径）
    async def interrupt_session_activity(self, session_key: str, chat_id: str,
                                         metadata: Optional[Dict[str, Any]] = None) -> None:
        """核心在 ``/stop``、``/new`` 时调我们 —— **这是中止态唯一的落地机会**。

        为什么不能只是「改个内存状态等下一帧」：``/stop`` 会让 stream consumer 直接
        return（``gateway/stream_consumer.py``：「Session reset: abandon rather than
        deliver stale deltas」），而 native 模式下 ``_abandon_native_stream`` 是**空操作**
        —— 于是**永远不会有收尾帧**。状态改在内存里、卡片纹丝不动，而且不报任何错。
        所以这里必须**自己把那张卡重绘成中止态**。

        纪律：
          * 全程包在 try 里，**永远不把异常往上抛**（这是核心的 ``/stop`` 路径，
            弄炸它等于 /stop 失效）；异常时只记日志。
          * 无论卡片重绘成功与否，都照常 ``super()`` —— 内核的「置停止标志 + 停打字」
            必须发生，那是这个方法的**本职**，我们不能因为它挡住中止。
          * 重绘用**现有的卡与现有的正文**（:attr:`_ld_streams` 里存着最后一帧的累积全文），
            不新增消息、不改内容，只换状态色。
        """
        # 状态先写内存（廉价、不会失败），这样无论后面哪一步出问题，本回合的颜色都是对的。
        try:
            self._ld_mark_stopped(chat_id)
        except Exception:  # pragma: no cover - 防御性
            logger.debug("[larkdeck] 中止状态写入失败", exc_info=True)

        # ⚠️ **先转发给内核，再重绘卡片** —— 顺序在 2026-09-13 被审计更正。
        # 原来把 super() 放在重绘之后，而重绘里有 await（可能多次串行 patch、
        # ``_run_blocking`` 又没有超时）：一旦这段被取消（网关关闭 / 上层 wait_for 超时）
        # 或长时间挂住，``except Exception`` 接不住 ``CancelledError``（它是 BaseException），
        # 内核那两件本职（``_active_sessions[session_key].set()`` + 停打字）就不会发生。
        # 中止是内核的职责、卡片只是装饰 —— 所以停止优先，重绘放最后。
        parent = super(LarkDeckMixin, self)
        method = getattr(parent, "interrupt_session_activity", None)
        if callable(method):
            # 签名按父类能力决定（``agent/interrupt_compat._accepts_keyword`` 是核心用的
            # 同一套判据）。⚠️ 必须拿**父类方法本身**去探 —— 曾经写成
            # ``getattr(type(parent), ...)``，而 ``parent`` 是 ``super()`` 对象、
            # ``type(parent)`` 恒为 ``super``，探针永远说「不支持 metadata」。
            # **不再**用运行时 ``except TypeError`` 兜底：那会把父类**调用两次**
            # （审计实测：父类内部抛 TypeError 时被跑了两遍，重复置停止事件 / 停打字）。
            if _compat.accepts_keyword(method, "metadata"):
                await method(session_key, chat_id, metadata=metadata)
            else:
                await method(session_key, chat_id)
        else:
            logger.debug("[larkdeck] 父类没有 interrupt_session_activity，只做卡片重绘")

        try:
            await self._ld_redraw_stopped(chat_id)
        except Exception as exc:  # pragma: no cover - 防御性
            logger.warning("[larkdeck] 中止态卡片重绘失败（中止已完成）: %s", exc, exc_info=True)

    def _ld_mark_stopped(self, chat_id: str) -> str:
        """把该 chat 对应会话标成中止（返回命中的 session_id，仅用于日志）。"""
        sid = _panel.mark_stopped(chat_id)
        if not sid:
            # 没有面板数据可改（本回合没有过程信息）—— 卡片仍然会被重绘成中止色，
            # 因为下面的 _ld_redraw_stopped 会显式带上 stopped 状态。
            logger.debug("[larkdeck] 中止：没有找到 %s 对应的面板会话", chat_id)
        return sid

    async def _ld_redraw_stopped(self, chat_id: str) -> bool:
        """把该 chat 自己发出的那张卡原地重绘成**中止态**。

        数据来源有两条（都在本实例里，不额外查网络）：
          1. :attr:`_ld_streams` —— ``chat:turn_id`` → 最后一帧的**累积全文**，
             native 路径下就是「用户中止时屏幕上已经打出来的那段」；
          2. :attr:`_ld_state` —— 非 native（edit / 降级）路径下没有活跃流，
             但那张卡是我们发的、``message_id`` 与最后渲染过的正文都记着。

        两条都找不到时**什么都不做**：凭空发一张新卡会多出一条消息（卡片是增强，
        不该因为中止而多出一条空消息）。
        """
        chat = str(chat_id or "").strip()
        if not chat or not getattr(self, "_client", None):
            return False
        with self._ld_lock:
            keys = [key for key, state in self._ld_streams.items()
                    if state.get("chat_id") == chat]
            fallback = None
            if not keys:
                # 非 native 路径：取这个 chat 最近更新过、且记着正文的那张卡
                candidates = [(value.get("last", 0.0), mid, value)
                              for mid, value in self._ld_state.items()
                              if (value.get("chat_id") == chat and value.get("last_text")
                                  and value.get("turn_card", True))]
                if candidates:
                    fallback = max(candidates, key=lambda item: item[0])
        if keys:
            ok = await self._ld_redraw_stopped_keys(chat, keys)
            self._ld_hb_note_final(chat)   # V075：/stop 无论重绘成败都进安静窗口
            return ok
        if fallback is None:
            # 提到 INFO：这一行是「中止后卡片为什么没变色」的唯一线索。
            # 静默失败是本项目的头号失败模式，所以不留 debug。
            logger.info("[larkdeck] 中止：这个 chat 没有可重绘的卡"
                        "（`_ld_streams` 无本 chat 的流，且 `_ld_state` 里没有带正文的卡 —— "
                        "可能还没建卡，或正文太大没保留副本）")
            self._ld_hb_note_final(chat)   # V075：没有卡可重绘也是终态，心跳不得再补卡
            return False
        _at, message_id, entry = fallback
        redrawn = await self._ld_redraw_one_stopped(
            chat, message_id, str(entry.get("last_text") or ""), entry.get("t0"))
        if redrawn:
            self._ld_hb_note_final(chat)   # V075：/stop 回落成功也进安静窗口
        return redrawn

    async def _ld_redraw_stopped_keys(self, chat: str, keys: List[str]) -> bool:
        redrawn = False
        for key in keys:
            state = self._ld_stream_get(key)
            if not state:
                continue
            message_id = str(state.get("message_id") or "")
            if not message_id:
                continue
            async with self._ld_card_lock(key):
                redrawn_ok = await self._ld_redraw_one_stopped(
                    chat, message_id, self._ld_stop_body(chat, state), state.get("t0"))
            if redrawn_ok:
                redrawn = True
                # ⚠️ **重绘成功后必须清掉这个流状态**（2026-09-13 审计）：
                # 不清的话，每个被中止的回合都会在 ``_ld_streams`` 里留一条（key 是
                # consumer 的 uuid、永不复用），于是**之后每次 /stop 都会把该 chat 的
                # 全部历史中止卡重画一遍** —— 串行网络往返全发生在 super() 之前，
                # /stop 延迟随中止次数线性增长，还会把 _MAX_STREAMS 的泄漏预算吃光。
                # 清掉后若内核奇迹般再送 finalize 帧，send_stream_frame 会返回 False，
                # 内核按 fail-open 回落 edit（消息不会丢）。
                self._ld_stream_pop(key)
        if redrawn:
            self._ld_hb_note_final(chat)
            logger.info("[larkdeck] 已把中止态重绘到卡片（chat=%s）", chat)
        return redrawn

    def _ld_stop_body(self, chat: str, state: Dict[str, Any]) -> str:
        """`/stop` 重绘正文选择（v0.7.0 P1.5）：

        own 模式只读 `last_rendered_body`（当前卡**实际写出的 visible slice**，
        尊重 `ck_offset`，不会把已封头段重放进最新卡）；字段缺失时按严格绑定取
        own，绝不回退 `state['last']`（那是 core 原始帧文本，可能含合成进度）。
        legacy 模式保持旧行为直到 P2b。
        """
        if self._ld_body_source() != "own":
            return str(state.get("last") or "")
        if "last_rendered_body" in state:
            return str(state.get("last_rendered_body") or "")
        return self._ld_stream_own_text(chat, state)

    async def _ld_redraw_one_stopped(self, chat: str, message_id: str, text: str,
                                     started: Any) -> bool:
        """把**一张**卡重绘成中止态。返回是否成功。

        R6a 审计中-3：这里的正文**也要过卫生** —— 它是**完整文本**（不是累积帧的中间态），
        而且来源是我们自己的追踪表（`_ld_streams` 的 `last` / `_ld_state` 的 `last_text`），
        收尾帧写的就是同一段文本。不做的话同一段模型输出会长成两个样子（审计实测：

            正常收尾写成： ``**磁盘报告**\n占用前三：A、B``
            被 /stop 写成： ``# 磁盘报告\n占用前三：**A、B``

        ）—— 用户在「掉 native / 被 /stop / 关掉 cards」的回合里看不到任何卫生。
        """
        _ld_visual_engine()
        _ld_card_status_header_enabled()
        _ld_show_reasoning()
        self._ld_heartbeat_cancel_chat(chat)
        try:
            # `/stop` 重绘是**用户最可能截图的那一帧**（v0.7.2 起页脚本来就没有短码；
            # 这里仍把真实 message_id/chat/t0/status 传下去 —— 页脚字段的值要**当下**的，
            # 不许退回「进程级快照」那套）。
            stopped_footer = self._ld_frame_footer(
                {"message_id": message_id, "chat_id": chat,
                 "t0": started, "status": _panel.STATUS_STOPPED})
            if _ld_visual_engine() == "structured":
                stopped_view = self._ld_cardview(
                    chat, _sanitize_for_send(text) or " ", status="stopped")
                stopped_view.footer = stopped_footer
                # ⚠️ 中止重绘**必须留住面板**：它是黄边的唯一载体（空回合也要画黄 ——
                # `test_stop_redraw_paints_an_empty_turn_yellow` 就是这条用户口径）。
                card = self._ld_fit_structured_card(stopped_view)
                # 中止重绘是**终态**：必须关掉流式态（legacy 分支的 `streaming=False` 一直在做，
                # 结构化分支漏了 —— 审计 B 实测 `config.streaming_mode=true`）。
                card["config"]["streaming_mode"] = False
            else:
                # 面板是状态色**唯一**的载体，legacy 分支必须**强制**给一个 stopped 面板：
                # 只靠 `_ld_panel` 会踩到一个实测过的坑 —— 该回合还没有任何过程数据时
                # （模型还在思考、还没调工具），快照里什么都没有 ⇒ 面板为 None ⇒
                # 「状态改了、卡片没变、还不报错」。
                # ⚠️ 2026-09-21 审计：函数**顶部**原先还有一句同样内容的赋值 —— 它是**死代码**
                # （structured 分支不读它、legacy 分支覆盖它），变异 `SEQ4` 打在那里被判 🟢 是
                # **正确**的（等价变异）。真正的载体就是这一行，变异也已重新指向它。
                panel = self._ld_panel(chat, report_empty=True) or _cards.unified_panel(
                    status=_panel.STATUS_STOPPED)
                card = self._ld_build_card(_sanitize_for_send(text) or " ", streaming=False,
                                           panel=panel, footer=stopped_footer)
            blob = json.dumps(card, ensure_ascii=False)
            if '"collapsible_panel"' not in blob:
                # 第十路审计：正文贴着飞书硬上限时，降载阶梯会把承载状态色的面板摘掉 ⇒
                # patch 发了、`code=0`、**载荷里没有颜色**，而日志还说「已把中止态重绘到卡片」。
                # 这条限流告警说明白「这次重绘没有颜色」——本条路径唯一诚实的线索。
                _log_no_colour_once()
            result = await self._ld_update_card(chat, message_id, card)
            if result is None or not getattr(result, "success", False):
                logger.warning("[larkdeck] 中止态卡片更新未成功（%s）",
                               getattr(result, "error", "unknown"))
                return False
            return True
        except Exception as exc:  # pragma: no cover - 防御性
            logger.warning("[larkdeck] 中止态卡片更新异常: %s", exc, exc_info=True)
            return False

    # ----------------------------------------------------------- send_clarify
    async def send_clarify(self, chat_id: str, question: str, choices: Optional[list],
                           clarify_id: str, session_key: str,
                           metadata: Optional[Dict[str, Any]] = None):
        """澄清交互卡 —— 按钮点击由本类的 ``_on_card_action_trigger`` 接住。

        无线索（开放式提问）时**必须**回落内置实现：内置会用文字发问并
        ``mark_awaiting_text``，靠网关的文本拦截器收答案。这是最可靠的路径。
        """
        fallback = lambda: super(LarkDeckMixin, self).send_clarify(  # noqa: E731
            chat_id, question, choices, clarify_id, session_key, metadata=metadata,
        )
        if not _cfg("clarify_cards") or not choices or not getattr(self, "_client", None):
            return await fallback()
        try:
            try:
                multi = _compat.clarify_multi_select(clarify_id)
            except Exception:  # pragma: no cover - compat 内部已兜底
                multi = False
            card = self._ld_build_clarify_card(
                question, list(choices), clarify_id=clarify_id,
                session_key=session_key, multi=multi)
            result = await self._ld_send_card(chat_id, card, metadata=metadata)
            if result is not None and getattr(result, "success", False):
                return result
            logger.warning("[larkdeck] 澄清卡发送未成功（%s），回落内置文字提问",
                           getattr(result, "error", "unknown"))
        except Exception as exc:
            logger.warning("[larkdeck] 澄清卡异常，回落父类文字提问: %s", exc, exc_info=True)
        return await fallback()

    # ------------------------------------------------------- 卡片点击回调
    def _on_card_action_trigger(self, data: Any) -> Any:
        """拦截 larkdeck 自己的按钮；其余点击原样交回父类实现。

        这是父类适配器在 ``_build_event_handler`` 里用
        ``register_p2_card_action_trigger(self._on_card_action_trigger)`` 注册的
        **绑定方法**，所以 MRO 优先的覆盖会自动生效 —— 无需另注册事件。

        交回父类实现那一步**必须自己再兜一层**：父类哪天改名/移除这个方法，
        ``super()`` 会抛 ``AttributeError`` 直接穿透进 SDK 回调线程，而这里正是
        「别人的卡」（审批卡等）的必经之路 —— 不能因为我们的兜底把点击整条炸掉。
        ``_on_card_action_trigger`` 已登记在 ``compat.CALLBACK_ADAPTER_ATTRS``。
        """
        try:
            event = getattr(data, "event", None)
            action = getattr(event, "action", None)
            value = self._ld_normalize_value(action)
            # 诊断（2026-09-24 多选表单提交落到内置 `/card` 合成命令）：只记形状不记内容值。
            _tag = str(getattr(action, "tag", "") or "")
            if _tag == "button" or getattr(action, "form_value", None):
                _raw_value = getattr(action, "value", None)
                _fv = getattr(action, "form_value", None)
                _raw_keys = (sorted(str(k) for k in _raw_value.keys())
                             if isinstance(_raw_value, dict) else type(_raw_value).__name__)
                _fv_keys = (sorted(str(k) for k in _fv.keys())
                            if isinstance(_fv, dict) else type(_fv).__name__)
                _opts = getattr(action, "options", None)
                _inp = getattr(action, "input_value", None)
                logger.info(
                    "[larkdeck] 卡片按钮形状 tag=%s value_keys=%s form_value_keys=%s "
                    "name=%r option=%r options_count=%s input_len=%s normalized_action=%s",
                    _tag, _raw_keys, _fv_keys, getattr(action, "name", None),
                    getattr(action, "option", None),
                    len(_opts) if isinstance(_opts, (list, tuple)) else None,
                    len(_inp) if isinstance(_inp, str) else None,
                    value.get(ACTION_KEY))
            if isinstance(value, dict) and value.get(ACTION_KEY) == ACTION_CLARIFY:
                return self._ld_handle_clarify_click(event=event, action=action, value=value)
            if _cards.is_probe_value(value):      # 判据只有一处（见 cards.is_probe_value）
                return self._ld_log_probe_click(event=event, action=action)
        except Exception as exc:
            logger.warning("[larkdeck] 处理卡片点击时异常: %s", exc, exc_info=True)
        return self._ld_passthrough_click(data)

    @staticmethod
    def _ld_normalize_value(action: Any) -> Dict[str, Any]:
        """把点击载荷的 ``action.value`` 归一成 dict（含两个**实战踩过**的形态）。

        * ``value`` 可能不是 dict 而是 **JSON 字符串** —— 同类项目
          （hermes-feishu-streaming-card 的取值器）专门为此写了 ``json.loads`` 兜底。
          我们不兜的话，`.get(ACTION_KEY)` 会抛 AttributeError，被外层 except 接住后
          **静默交回内置实现** —— 用户的点击就是「点了没反应」（本项目最怕的失败形态）。
        * 表单提交按钮（``form_action_type=submit``）的回调 ``value`` 带按钮自己的路由键，
          多选值在 ``action.form_value["clarify_options"]``（2026-09-24 起多选澄清卡用的就是
          这个形态）。这里只并回**我们自己的键**，绝不整体合并（免得污染判断）。
        """
        raw = getattr(action, "value", None)
        value: Dict[str, Any] = {}
        if isinstance(raw, dict):
            value = dict(raw)
        elif isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                value = parsed
        form_value = getattr(action, "form_value", None)
        if isinstance(form_value, dict):
            for key in (ACTION_KEY, "clarify_id", "session_key", "question", "answer",
                        "options", "option", "input_value"):
                if key not in value and form_value.get(key) is not None:
                    value[key] = form_value[key]
            # 2.0 表单提交：多选值在 `form_value["clarify_options"]`（组件 name），
            # 路由键在提交按钮自己的 `value` 里；统一并回 `value["options"]` 交给
            # `_ld_clarify_answer` 走多选解析。
            if "options" not in value and form_value.get("clarify_options") is not None:
                value["options"] = form_value["clarify_options"]
        return value

    def _ld_log_probe_click(self, *, event: Any, action: Any) -> Any:
        """**方言探针**：把一次探针点击的原始载荷按 INFO 打进日志，别的什么都不做。

        为什么需要它：卡片方言的结论只能靠**真机点击**确立（官方文档 + 一手实测，
        不抄第三方注释 —— 见 ``AGENTS.md`` 不变量 5）。而点击事件被 WebSocket 送进
        正在跑的网关，探针脚本接不到，所以「到底有没有点进来、载荷长什么样」只能由
        生产代码里这一处如实记录。

        它只在值里带 ``cards.PROBE_VALUE_KEY`` 时触发（真卡从不带这个键），
        所以不是常规流量上的噪声；返回「无卡片变更」，不改任何状态。
        """
        def _get(obj: Any, name: str) -> Any:
            return getattr(obj, name, None)

        operator = _get(event, "operator")
        context = _get(event, "context")
        logger.info(
            "[larkdeck] 探针点击到达 ✅ tag=%s option=%r input_value=%r value=%r "
            "open_id=%s chat_id=%s token=%s",
            _get(action, "tag"), _get(action, "option"), _get(action, "input_value"),
            _get(action, "value"), _get(operator, "open_id"),
            _get(context, "open_chat_id") or _get(context, "chat_id"),
            bool(_get(event, "token")),
        )
        return self._ld_card_response_safe()

    def _ld_passthrough_click(self, data: Any) -> Any:
        """把点击原样交回内置实现；内置没有该方法时安全收场，绝不抛进回调线程。"""
        fallback = getattr(super(), "_on_card_action_trigger", None)
        if not callable(fallback):
            logger.warning("[larkdeck] 官方 Feishu 适配器没有 _on_card_action_trigger，放弃这次点击")
            return self._ld_card_response_safe()
        try:
            return fallback(data)
        except Exception as exc:
            logger.warning("[larkdeck] 内置点击处理异常: %s", exc, exc_info=True)
            return self._ld_card_response_safe()

    def _ld_card_response_safe(self, card_data: Optional[Dict[str, Any]] = None) -> Any:
        """构造回调响应；给了 ``card_data`` 就**内联换卡**（省一次 API 调用）。

        前提（官方源码）：内置 ``_card_response(card_data=None)`` 内部构造
        ``CallBackCard(type="raw", data=card_data)`` ⇒ 回调响应里直接带上新卡，飞书客户端
        就地重绘。它同时天然规避「方言混用」：回调响应只接受**一整张卡**。

        三条纪律（缺一条都会变成用户可见的失灵）：
          * **绝不抛**：这个函数跑在 SDK 回调线程上，抛出去就是把一次点击整条炸掉 ——
            连「别人的卡」（审批卡）的点击都走这条路；
          * **换卡能力要探测**（``compat.accepts_positional``）：不同版本的内置形参可能改名，
            而我们是**位置传参**，真契约只是「能不能收下这张卡」；收不下就退回无参调用
            （= 不改卡，但点击仍然正确生效）；
          * **卡片构造在调用方完成**：这里只负责把已经算好的卡交出去，构造失败由调用方
            兜住并退回无参调用。
        """
        build = getattr(self, "_card_response", None)
        if not callable(build):
            return None
        if card_data is not None:
            if _compat.accepts_positional(build, 1):
                try:
                    return build(card_data)
                except Exception as exc:
                    # 兜一层：签名探测说是「能收」，实际却抛了（装饰器 / 内部 TypeError）。
                    # 不把这次点击变成错误，退回「不改卡」的无参响应。
                    #
                    # ⚠️ **这一层不许删**（R8 审计中-5：撤掉它四门禁全绿）。异常穿透的代价
                    # **不是**「什么都没发生」：它会一路冒到 `_on_card_action_trigger` 的外层
                    # `except`，于是走 `_ld_passthrough_click` → **内置实现**；而内置对不认识的
                    # value 的做法是把它当成一条合成命令 `"/card button {…载荷…}"`
                    # **发进会话**（Hermes `plugins/platforms/feishu/adapter.py:2083` /
                    # `2340-2355`），卡片还不换 —— 用户会在聊天里看到自己的点击载荷原文，
                    # 而看到的内容与「不改卡但点击生效」是两件完全不同的事。
                    # `test_clarify_inline_swap_fallback_never_returns_to_builtin` 钉这条。
                    logger.warning("[larkdeck] 内联换卡失败，退回无卡片变更: %s", exc)
                    return self._ld_response_without_card(build)
            logger.warning("[larkdeck] 内置 _card_response 不接受卡片实参 ⇒ 本次点击不换卡"
                           "（点击本身已生效，只是卡片没重绘）")
            return self._ld_response_without_card(build)
        try:
            return build()
        except Exception as exc:
            logger.debug("[larkdeck] _card_response 失败: %s", exc, exc_info=True)
            return None

    def _ld_response_without_card(self, build: Any) -> Any:
        """**无法内联换卡**时的响应：不改卡，但补一条「已提交」toast。

        走到这里的两种情况（都在**提交已经成功**之后）：
          * 核心那侧的 ``_card_response`` 不收卡片实参（老签名，审计低-1 实测的形态）；
          * 探测说「能收」、真调用却抛了（装饰器 / 内部错误，审计中-5 那层兜底）。

        两种情况下用户的处境一样：**答案已经送达 agent**，但卡片不会重绘。而以前这条路上
        是「卡片不动 + 无 toast + 只有一行 WARNING」—— 用户看到的是**点了没反应**，
        于是他会再点一次，而第二次必然 ``not committed`` ⇒ 吃一条**误报**的失败提示
        （答案早就交上去了）。

        为什么可以「不换卡却说话」：toast **不可能**覆盖卡片状态，所以它与
        「失败态绝不换卡」那条纪律不冲突（那条防的是「换卡把已确认退回待答」）。
        拿不到 toast 类（老 SDK）时退回不带卡的原响应 —— 与改前行为一致，**绝不抛**。

        `build` 由调用方传入（就是 ``self._card_response`` 本身），本函数**不再自己探测签名**，
        免得两条判据分叉。
        """
        response = self._ld_toast_response(kind="success", text_key="clarify.toast_submitted")
        if response is not None:
            return response
        try:
            return build()
        except Exception as exc:
            logger.debug("[larkdeck] _card_response 失败: %s", exc, exc_info=True)
            return None

    @staticmethod
    def _ld_toast_classes() -> Any:
        """``(P2CardActionTriggerResponse, CallBackToast)``；取不到就 ``(None, None)``。

        ⚠️ 懒取 + **可注入**：``test_units.py`` 是零 Hermes 依赖的，绝不能让它 import
        ``lark_oapi``（系统解释器上没有这个包 ⇒ 单测会以「与真实原因无关的失败」红掉）。
        单测把这两个类换成哑对象，验的是**我们怎么填字段**，不是 SDK 能不能 import。
        """
        try:
            from lark_oapi.event.callback.model.p2_card_action_trigger import (
                CallBackToast, P2CardActionTriggerResponse)
            return P2CardActionTriggerResponse, CallBackToast
        except Exception:
            return None, None

    def _ld_toast_response(self, *, kind: str, text_key: str) -> Any:
        """**只弹 toast、不动卡**的回调响应；构造不出来返回 ``None``（调用方退回无变更）。

        为什么需要它：失败态与「其他」提示态都**必须保住用户眼前那张卡** ——
        把卡换成别的东西，会让一次**迟到的重复点击**把「已确认」回退成「待答」，
        而那个错误是不可逆的（用户看到自己确认过的卡又变回待答）。toast 正是飞书为这种
        瞬时提示提供的原生机制（``CallBackToast{type, content, i18n}``）。
        ``i18n`` 一起填，客户端按自己的语言挑一份 —— 与卡片文案同一套规则。
        """
        response_cls, toast_cls = self._ld_toast_classes()
        if response_cls is None or toast_cls is None:
            return None
        try:
            text = _i18n.i18n_text(text_key)
            toast = toast_cls()
            toast.type = str(kind or "info")
            toast.content = str(text.get("content") or "")
            locales = text.get("i18n_content")
            if isinstance(locales, dict) and locales:
                toast.i18n = dict(locales)
            response = response_cls()
            response.toast = toast
            return response
        except Exception as exc:      # pragma: no cover - 防御性
            logger.debug("[larkdeck] toast 响应构造失败: %s", exc, exc_info=True)
            return None

    def _ld_toast_or_noop(self, *, kind: str, text_key: str) -> Any:
        """优先「只弹 toast、不动卡」，构造不出来就退回「无变更」响应（**绝不抛**）。"""
        response = self._ld_toast_response(kind=kind, text_key=text_key)
        if response is not None:
            return response
        return self._ld_card_response_safe()

    @staticmethod
    def _ld_build_clarify_card(question: str, choices: List[str], *, clarify_id: str,
                               session_key: str, multi: bool) -> Dict[str, Any]:
        """按 ``clarify_dialect`` 选澄清卡方言。

        默认现在是 **2.0**（``select_static`` / ``multi_select_static`` / ``input`` +
        组件级 ``behaviors``）。翻这个默认值的前提在 :data:`_DEFAULTS` 与 ``AGENTS.md``
        不变量 5 里写死了两条，**两条都在 2026-09-13 满足并留了证据**：
          ① 真机点一次 —— 探针 ⑫（2.0 ``select_static``）点下去后网关日志出现
             ``[larkdeck] 探针点击到达 ✅ tag=select_static option='opt_a'``；
             探针 ⑬⑭（真 2.0 澄清卡）点下去后出现 ``澄清提交未生效（clarify=probe-c2）``
             —— 说明点击**到达并正确解析出 clarify id**（探针卡没在网关登记澄清，所以
             「没东西可解」是预期，不是失灵）；
          ② ``check_clarify_e2e.py`` 的 2.0 场景全绿。
        取到不认识的值时按 1.0 处理（不猜、不抛）。
        """
        dialect = str(_cfg_raw("clarify_dialect") or "1.0").strip()
        if dialect == "2.0":
            return _cards.clarify_card_2(question, choices, clarify_id=clarify_id,
                                         session_key=session_key, multi=multi)
        return _cards.clarify_card(question, choices, clarify_id=clarify_id,
                                   session_key=session_key, multi=multi)

    @staticmethod
    def _ld_build_resolved_card(*, question: str, answer: Any,
                                user_name: str) -> Dict[str, Any]:
        """已答复卡必须与待答卡**同方言**（换方言会让飞书丢弃这一帧）。"""
        dialect = str(_cfg_raw("clarify_dialect") or "1.0").strip()
        if dialect == "2.0":
            return _cards.clarify_resolved_card_2(question=question, answer=answer,
                                                  user_name=user_name)
        return _cards.clarify_resolved_card(question=question, answer=str(answer),
                                            user_name=user_name)

    def _ld_click_display_name(self, open_id: str) -> str:
        """点击者在已答复卡上的署名：**拿不到就返回空串**，绝不把 open_id 当名字（V079）。

        名字只是装饰，这里也绝不抛 —— 抛出去会把一次已经成功的点击回填炸掉。
        """
        try:
            return str(self._get_cached_sender_name(open_id) or "")
        except Exception:  # pragma: no cover - 防御性
            return ""

    @staticmethod
    def _ld_typing_text_key() -> str:
        """「其他（我直接输入）」的提示文案按**当前方言**选（审计低-3）。

        1.0 澄清卡（``cards._clarify_elements``）只有按钮 + 一个「其他（我直接输入）」按钮，
        **根本没有输入框** —— 在那里说「请在输入框里输入答案」是错话（用户会去找一个不存在的东西）。
        2.0 卡有 ``input`` 组件，那条文案才成立。

        判据与 `_ld_build_clarify_card` / `_ld_build_resolved_card` 同源（都读
        ``clarify_dialect``，认不出的值按 1.0 处理）—— 三处各写一份字面量就会分叉，
        所以这里也照抄那条规则，并有单测同时钉两种方言。
        """
        dialect = str(_cfg_raw("clarify_dialect") or "1.0").strip()
        return "clarify.toast_typing" if dialect == "2.0" else "clarify.toast_typing_text"

    @staticmethod
    def _ld_clarify_answer(action: Any, value: Dict[str, Any]) -> "tuple[Any, str]":
        """从点击载荷里取出答案 —— 返回 ``(answer, mode)``，``mode`` ∈
        ``{"choice", "multi", "text", "none"}``。

        三种方言/组件各把答案放在不同字段（**官方回调文档 + SDK 模型**）：
          * 1.0 按钮：``action.value`` 里我们自己的 ``answer``（**choice**）；
          * 2.0 `select_static`（单选）：``action.option``（**字符串**）（**choice**）；
          * 2.0 `multi_select_static`（多选）：``action.options``（**string[]**，
            官方文档第 48 行；SDK 模型 ``p2_card_action_trigger.py`` 里
            ``options: List[str]`` 而 ``option: str``）→ 拼成 **JSON 数组字符串**（**multi**，
            与核心 ``_coerce_multi_select_text`` 的规范形式一致）；
          * 2.0 `input`：``action.input_value`` 是自由文本（**text**）。

        ⚠️ **2026-09-13 审计更正了字段名，并顺带纠正了一个更重要的判断**：
          1. 多选的值在 ``action.options``（**复数**），不是 ``option`` —— 这条是硬 bug：
             只读 ``option`` 时官方形状的载荷直接落到 ``mode="none"``，用户「选完没反应」。
          2. 答案形态：工具侧（``clarify_tool._clean_answer`` →
             ``_parse_multi_select_response``）**两种都能解**——JSON 数组字符串走
             ``json.loads``、逗号串走 ``split(",")``（本机实测两者输出相同）。
             取 **JSON 数组**：它是核心 ``_coerce_multi_select_text`` 的规范形式，
             而且**选项文本里含逗号时不会被打散**。
             （审计原报告说「JSON 一律被拒」，那是**文字回答**那条路径
             （``clarify_gateway._coerce_text_response_detailed``）的行为；我们多选点击
             走的是 ``resolve_gateway_clarify``，两者不是一回事 —— 别把一条路径的
             结论当成另一条的。）

        ``mode == "none"`` 表示载荷里什么都没有 —— 调用方保持安静、不要提交空答案。
        """
        options = getattr(action, "options", None)
        if options is None and isinstance(value, dict):
            # 2.0 表单提交：值在 form_value，已由 `_ld_normalize_value` 并进 value["options"]
            options = value.get("options")
        if isinstance(options, str) and options.strip():
            # 线格式可能是 "A,B"（视客户端/版本），与 list 等价处理
            options = [part.strip() for part in options.split(",") if part.strip()]
        if isinstance(options, (list, tuple)) and options:
            return json.dumps([str(item) for item in options], ensure_ascii=False), "multi"
        option = getattr(action, "option", None)
        if option is None and isinstance(value, dict):
            option = value.get("option")
        if isinstance(option, str) and option.strip():
            return option, "choice"
        typed = getattr(action, "input_value", None)
        if typed is None and isinstance(value, dict):
            typed = value.get("input_value")
        if isinstance(typed, str) and typed.strip():
            return typed.strip(), "text"
        fallback = value.get("answer") if isinstance(value, dict) else None
        if fallback is None:
            return None, "none"
        return fallback, "choice"

    def _ld_note_clarify_answered(self, event: Any, *, awaiting_text: bool) -> None:
        """点击成功后：同步标面板（乐观），异步刷主卡正文/面板。绝不抛进回调线程。"""
        chat_id = _event_chat_id(event)
        marked = False
        try:
            marked = _panel.mark_clarify_clicked(
                chat_id, awaiting_text=awaiting_text) is not None
        except Exception:                    # pragma: no cover - 防御性
            logger.debug("[larkdeck] clarify 面板乐观更新失败", exc_info=True)
        if not chat_id:
            logger.info("[larkdeck] clarify 点击已提交，但事件里没有 chat_id，主卡无法即时刷新"
                        "（marked=%s）", marked)
            return
        text_key = ("clarify.main_text_pending" if awaiting_text
                    else "clarify.main_choice_received")
        scheduled = self._ld_schedule_clarify_refresh(chat_id, _i18n.t(text_key))
        logger.info("[larkdeck] clarify 点击已提交：chat=%s awaiting=%s 面板乐观标记=%s 主卡刷新"
                    "调度=%s", chat_id, awaiting_text, marked, scheduled)

    def _ld_schedule_clarify_refresh(self, chat_id: str, body_text: str) -> bool:
        """把主卡刷新挂到网关 loop；调度失败只留 DEBUG（点击本身已生效）。"""
        loop = getattr(self, "_loop", None)
        if not self._loop_accepts_callbacks(loop):
            logger.info("[larkdeck] clarify 主卡刷新未调度：适配器 loop 不可用（chat=%s）", chat_id)
            return False
        try:
            asyncio.run_coroutine_threadsafe(
                self._ld_clarify_refresh_card(str(chat_id or ""), str(body_text or "")), loop)
            return True
        except Exception as exc:             # pragma: no cover - 防御性
            logger.info("[larkdeck] clarify 主卡刷新调度失败：%s（chat=%s）", exc, chat_id)
            return False

    async def _ld_clarify_refresh_card(self, chat: str, body_text: str) -> bool:
        """把点击结果写回**仍在等待澄清边界上**的那张主卡（结构化车道）。

        只认 `ck_clarify_waiting` 标记：没有这个标记说明卡已经继续/换新，绝不能拿旧状态
        去覆盖后续回合的正文。面板写失败不阻断正文；元素通道若已关流（300309 等）则回落
        一次整卡 patch。
        """
        chat = str(chat or "").strip()
        body_text = str(body_text or "")
        if not chat or not body_text:
            return False
        keys = self._ld_hb_candidates(chat)
        if len(keys) != 1:
            logger.info("[larkdeck] clarify 主卡刷新跳过：候选卡=%d（chat=%s）", len(keys), chat)
            return False
        key = keys[0]
        async with self._ld_card_lock(key):
            state = self._ld_stream_get(key)
            if not isinstance(state, dict) or not state.get("ck_clarify_waiting"):
                logger.info("[larkdeck] clarify 主卡刷新跳过：等待标记已失效（chat=%s key=%s）",
                            chat, key)
                return False
            if (str(state.get("engine") or "") != "structured"
                    or state.get("engine_stamp") == "degraded"):
                logger.info("[larkdeck] clarify 主卡刷新跳过：车道不是 structured（chat=%s）", chat)
                return False
            card_id = str(state.get("card_id") or "")
            if not card_id:
                logger.info("[larkdeck] clarify 主卡刷新跳过：card_id 为空（chat=%s）", chat)
                return False
            view = self._ld_cardview(chat, body_text,
                                     # V084：点击澄清后卡上要显示**当前**状态词
                                     # （唯一判据；用户刚答完 ⇒ 通常是「正在生成」/「正在执行工具」）。
                                     status=self._ld_live_status(
                                         chat_id=chat, key=key,
                                         message_id=state.get("message_id"),
                                         segment_final=False) or "processing",
                                     started=state.get("t0"),
                                     message_id=state.get("message_id"))
            self._ld_apply_hb_title(view, state)
            view.loading_hint = False
            partial, signature, round_updates = _ck_panel_partial_for_state(view.panel, state)
            seq = _ck_seq(state)
            live = dict(state)
            panel_changed = (view.panel_enabled
                             and signature != state.get("ck_panel_sig"))
            if panel_changed:
                seq += 1
                res = await self._ld_ck_partial(card_id, "panel", partial, seq)
                _ck_window_note(live, time.monotonic())
                if res.ok:
                    live["ck_panel_sig"] = signature
                    live.update(round_updates)
                else:
                    if int(res.code) == 300313:
                        live["ck_panel_missing"] = True
                    elif res.code in _CARD_DEATH_DECOR_CODES:
                        live["ck_degrade"] = int(res.code)
                        live["engine_stamp"] = "degraded"
                        live["card_id"] = ""
                    _log_ck_decor_write_failed_once(
                        [_CkOp("panel", "", _CK_ROLE_PANEL)], res.code, msg=res.msg)
            seq += 1
            wrote = await self._ld_ck_write(card_id, _cards.CARDKIT_ANSWER_ID, body_text, seq)
            if wrote.ok:
                live["ck_seq"] = seq
                live["last_rendered_body"] = body_text
                # V084（A 路 1）：页脚也必须跟着刷新 —— 边界帧写的是「⏸ 等待你的选择」，
                # 点击后 `mark_clarify_clicked` 已把工具置 ok，卡面却还挂着"等待你的选择"
                # （真机阻塞工具返回前约 37s）。判据已经在上面算过，这里把同一结果写出去。
                footer_text = view.footer or " "
                if (_cards.CARDKIT_FOOTER_ID in self._ld_ck_elems(state)
                        and live.get("ck_footer") != footer_text):
                    seq += 1
                    fres = await self._ld_ck_batch(
                        card_id,
                        [_CkOp(_cards.CARDKIT_FOOTER_ID, footer_text, _CK_ROLE_DECOR)], seq)
                    if fres.ok:
                        live["ck_seq"] = seq
                        live["ck_footer"] = footer_text
                    else:
                        # 页脚是装饰：失败**不许**把已经成功的正文/面板刷新整体判失败
                        # （正文已写出去、用户已经看到），只如实记一条日志。
                        # ⚠️ 但这一笔已经**消费掉了 seq** ⇒ 必须落账（否则下一次写
                        # 复用同号 ⇒ 飞书 300317「sequence number compare failed」⇒
                        # 误判卡级死法）；与 `_ld_heartbeat_tick` 的页脚失败处置同一条纪律。
                        live["ck_seq"] = seq
                        _log_ck_decor_write_failed_once(
                            [_CkOp(_cards.CARDKIT_FOOTER_ID, footer_text, _CK_ROLE_DECOR)],
                            fres.code, msg=fres.msg)
                # `ck_clarify_waiting` 保留：真正的下一帧到达时会清掉它；在到达之前，
                # 再点、post_tool_call 后再次刷新仍能定位到这张卡。
                self._ld_stream_put(key, live)
                _context.note_frame_ok()
                logger.info("[larkdeck] clarify 主卡已刷新（chat=%s body=%r）", chat, body_text[:40])
                return True
            # 元素通道不可用（会话被其它路径关闭 / 序号问题）：回落同一张卡的整卡 patch。
            logger.info("[larkdeck] clarify 主卡元素写入失败（code=%s），整卡 patch 兜底",
                        wrote.code)
            card = self._ld_render_card(
                chat, body_text,
                # v0.7.23：**保持流式位**（`streaming=True` ⇒ `config.streaming_mode=true`）。
                # 真机实测（2026-10-12，`tests/probe_degrade_lane.py` V1b/V2b）：带
                # `streaming_mode=true` 的整卡 patch **不关**元素通道；关掉流式位的那种
                # 整卡 patch 才会让后续元素写吃 300309。这条兜底过去传 `False` ⇒ 兜底成功
                # 之后 `card_id` 仍指着这张卡，下一帧又白挨一次 300309（虽然 0.7.20 起会
                # 自动续命，但那是白折腾）。保持流式位后，`card_id` 继续有效是**对的**。
                streaming=True,
                # V084：`status_locked=True` 的调用方**必须**传唯一判据的结果
                # （不是字面 processing）—— 否则这条兜底路径会把状态词写回旧口径。
                status=self._ld_live_status(
                    chat_id=chat, key=key, message_id=state.get("message_id"),
                    segment_final=False) or "processing",
                panel=self._ld_panel(chat, report_empty=True), footer=None,
                started=state.get("t0"), message_id=state.get("message_id"),
                turn_card=True, status_locked=True)
            updated = await self._ld_update_card(
                chat, str(state.get("message_id") or ""), card)
            ok = updated is not None and getattr(updated, "success", False)
            if ok:
                live["last_rendered_body"] = body_text
                self._ld_stream_put(key, live)
            logger.info("[larkdeck] clarify 主卡整卡兜底刷新：ok=%s（chat=%s）", ok, chat)
            return bool(ok)

    def _ld_handle_clarify_click(self, *, event: Any, action: Any,
                                 value: Dict[str, Any]) -> Any:
        """把一次澄清点击变成 ``resolve_gateway_clarify`` 调用，并原地更新卡片。

        ``action`` 是载荷里的 ``event.action``：1.0 的答案在 ``value["answer"]``，
        2.0 的在 ``action.option``（下拉）或 ``action.input_value``（输入框）——
        取值规则见 :meth:`_ld_clarify_answer`。
        """
        clarify_id = str(value.get("clarify_id") or "")
        if not clarify_id:
            logger.warning("[larkdeck] 澄清点击缺少 clarify_id，回一条 toast（P1b：不再静默）")
            return self._ld_toast_or_noop(kind="error", text_key="clarify.toast_missing_id")
        answer, mode = self._ld_clarify_answer(action, value)
        if mode == "none":
            # ⚠️ **以前这里是完全静默的**（R8 审计中-2，本项目头号失败模式）。
            #
            # 这条分支在**默认方言（2.0）**上就有三条入口 —— 2.0 的 `input` 组件
            # `behaviors.value` 里**刻意没有** `answer` 键（模式由载荷推导，
            # 见 `cards.clarify_card_2`），所以：
            #   ① 输入框空着回车（`input_value=''`）；② 只输了空白（`'   '`）；
            #   ③ 多选把勾选**全部取消**再提交（`options=[]`；
            #      而 `options=["A"]` 走 multi、`options=[]` 落这里 —— 代码可判，无需真机）。
            # 三种情况下用户屏幕上一个像素都不动，而本项目为另外三条路径都加了提示。
            logger.warning("[larkdeck] 澄清点击里既没有 answer 也没有 option/input_value"
                           "（空提交）—— 回一条提示，不再静默")
            # ⚠️ **留白（R8 审计明确留下的）**：「空输入框按回车、客户端到底发不发
            # `card.action.trigger`」这半边**只有真机能答** —— 飞书可能根本不发回调
            # （那这条就是死代码，属低而非中），也可能发一个 `input_value=''` 的回调。
            # **我没有验证过**，这里也**不假装**验证过；写下来的理由是「收到一个解析不出来的
            # 空点击 ⇒ 回一条提示」在任何一种可能下都不会比静默更糟。
            return self._ld_toast_or_noop(kind="error", text_key="clarify.toast_empty")

        operator = getattr(event, "operator", None)
        open_id = str(getattr(operator, "open_id", "") or "")
        user_id = str(getattr(operator, "user_id", "") or "")
        union_id = str(getattr(operator, "union_id", "") or "")
        if not _compat.operator_authorized(
                self, open_id=open_id, user_id=user_id, union_id=union_id,
                chat_id=_event_chat_id(event)):
            logger.warning("[larkdeck] 未授权的澄清点击 by %s，回一条 toast（P1b）",
                           open_id or "<unknown>")
            return self._ld_toast_or_noop(kind="error", text_key="clarify.toast_unauthorized")

        loop = self._loop
        if not self._loop_accepts_callbacks(loop):
            logger.warning("[larkdeck] 适配器 loop 未就绪，回一条 toast（P1b：不再静默）")
            return self._ld_toast_or_noop(kind="error", text_key="clarify.toast_unavailable")

        is_other = answer == _cards.OTHER_VALUE
        question = str(value.get("question") or "")
        session_key = str(value.get("session_key") or "")

        if mode == "text":
            # 输入框的自由文本。**两步，顺序不能反**：
            #
            # ① 先把这条澄清切成「等待文字输入」—— 用户点输入框本身就是 1.0 里「其他
            #    （我直接输入）」那个按钮的等价物。不做这一步，核心的判据会对「选项题 +
            #    散文」返回 `rejected_prose`：用户**打了字、回车、什么都没发生、也没有提示**
            #    （2026-09-13 审计实测：输入「我想先观察一下再说」→ 不提交、只有 WARNING）。
            # ② 再按**这张卡自己的** clarify_id 解析（编号 / 标签 / 多选都走核心规则）。
            #    核心给「用户直接打字回复」用的入口取的是该 session 最旧的待答澄清，
            #    同 session 两条待答时会答错问题，所以不能用它。
            try:
                _compat.clarify_mark_awaiting_text(clarify_id)
            except Exception:  # pragma: no cover - 防御性
                logger.debug("[larkdeck] 切换文字等待态失败", exc_info=True)
            outcome = _compat.clarify_text_answer(clarify_id, str(answer))
            if outcome != _compat.CLARIFY_TEXT_RESOLVED:
                logger.warning("[larkdeck] 澄清输入框的内容没有被接受（%s · session=%s）"
                               "—— 卡片保持原样（%s）", outcome, session_key[:8],
                               "该澄清已消失" if outcome == _compat.CLARIFY_TEXT_NO_PENDING
                               else "用户可换个说法重试")
                # 卡片**保持原样**（用户还要在上面改答案重试），只弹一条提示让他知道
                # 「东西收到了但没生效」—— 静默不动会让人以为点了没反应。
                #
                # ⚠️ **按判定分流，不能塌缩成一句**（审计低-2）：四种判定里只有
                # `REJECTED_*` 是「换个说法/换个选项就能救回来」的；`NO_PENDING` 表示这条
                # 澄清**已经没了**（`compat.py` 的 entry is None / event 已 set），
                # 对它说「请重试」是**错话** —— 重试永远不会成功。判据本身在 compat 里
                # 有唯一来源（`CLARIFY_TEXT_NO_PENDING`），这里只做二选一，不猜。
                return self._ld_toast_or_noop(
                    kind="error",
                    text_key="clarify.toast_no_pending"
                    if outcome == _compat.CLARIFY_TEXT_NO_PENDING
                    else "clarify.toast_rejected")
            self._ld_note_clarify_answered(event, awaiting_text=False)
            user_name = self._ld_click_display_name(open_id)
            return self._ld_card_response_safe(
                self._ld_build_resolved_card(question=question, answer=answer,
                                             user_name=user_name))

        # 提交是**同步**的：网关那两处只做「锁内 dict 取写 + threading.Event.set()」，
        # 不碰事件循环（已对 Hermes 源码核实），所以能当场拿到真实结果。
        # 而这正是关键：**「没抛异常」不等于提交成功** —— 重复点击，或点击一个已被
        # 超时/文字回答消费掉的澄清时，网关返回 False。此时若仍把卡片换成「已答复」，
        # 就会出现「卡片说已收到、agent 却仍阻塞在网关」：答案永久丢失，且卡片已变
        # 已解状态，用户连重试的机会都没有。所以只有真的提交成功才回填卡片。
        try:
            if is_other:
                # 「其他」不提交答案，只把该 clarify 切成等待文字输入。
                committed = _compat.clarify_mark_awaiting_text(clarify_id)
            else:
                committed = _compat.clarify_resolve_gateway_clarify(clarify_id, str(answer))
        except Exception as exc:
            logger.error("[larkdeck] 澄清提交异常: %s", exc, exc_info=True)
            committed = False

        if not committed:
            logger.warning("[larkdeck] 澄清提交未生效（clarify=%s）—— 该澄清已被处理或已过期；"
                           "卡片保持原样，无需重复点击", clarify_id)
            # ⚠️ **只能弹 toast、绝不能换卡**：这一条最常见的触发者是「一次迟到的重复点击」
            # （用户点了两下 / 网络重放）。那一瞬间卡片可能已经被前一次点击换成了「已确认」，
            # 若这里回一张「待答 + 失败提示」，用户就会看到自己确认过的卡被退回待答 ——
            # 而答案其实早已送达 agent。toast 既能告知失败，又不可能覆盖卡片状态。
            #
            # ⚠️⚠️ **这一支必须排在下面的 `if is_other:` 之前**（R8 审计中-3：把条件改成
            # `if not committed and not is_other:` 四门禁全绿）。反过来之后，组合是
            # **「提示说错话」**：点「其他」而这澄清已失效 ⇒ 用户被告知「去输入框打字」，
            # 于是他打字 —— 而网关注册表里已经没有这条澄清，`clarify_text_answer` 会返回
            # `NO_PENDING`，他的文字会变成一条**普通聊天消息**（更坏的是：他以为自己答上了）。
            # 判据是「用户被告知的是**失败**还是**去打字**」，由
            # `test_clarify_failed_priority_beats_other_hint` 钉住（载荷：is_other 且 commit=False）。
            return self._ld_toast_or_noop(kind="error", text_key="clarify.toast_failed")

        if is_other:
            # 「其他」不提交答案，只把该澄清切成等待文字输入 —— 卡片保持不变（用户要在
            # 卡片上继续输入），用 toast 告诉他下一步做什么。文案按方言选（1.0 卡没有输入框）。
            self._ld_note_clarify_answered(event, awaiting_text=True)
            return self._ld_toast_or_noop(kind="info", text_key=self._ld_typing_text_key())

        self._ld_note_clarify_answered(event, awaiting_text=False)
        user_name = self._ld_click_display_name(open_id)
        # 回填卡必须与待答卡同方言，否则飞书会**静默丢弃**这一帧（HFC 踩过）
        return self._ld_card_response_safe(
            self._ld_build_resolved_card(question=question, answer=answer, user_name=user_name)
        )


# --------------------------------------------------------------------------- #
# 组装
# --------------------------------------------------------------------------- #
#: ⚠️ R11-A0 的**明确决定：这两个缓存留在「每个世代各一份」，不进共享盒子**。
#: 它们缓存的是**代码**（内置工厂 → 官方类、官方类 → 我们叠出来的类），不是结论：
#: 共享的话，第二世代会直接复用**第一世代那份合并类**，于是「活适配器」永远跑第一世代的
#: 代码，而钩子跑第二世代 —— 插件升级后只做一次重载（不重启进程）时，两边就是**不同版本的
#: 代码在同一个回合里协作**。留在各世代 + 下面 `_official_base_class()` 剥掉旧层，
#: 得到的正是「第二世代的混入 + 官方基类」：单一混入层、代码同一个世代。
_BASE_CLASSES: Dict[Any, type] = {}
_MERGED_CLASSES: Dict[type, type] = {}


def _ld_response_code(response: Any) -> int:
    """从飞书 SDK 响应里取出错误码（取不到返回 0，即「不是已知错误码」）。"""
    if isinstance(response, dict):
        raw = response.get("code")
    else:
        raw = getattr(response, "code", None)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _log_probe_report(report: Dict[str, Any]) -> None:
    """把 ``compat.probe_report()`` 的能力快照打进日志（缺失项提级到 WARNING）。

    这是「只探测上报」里那个**上报** —— 没有它，CALLBACK 两组的探测只在单测里跑过，
    生产代码从不调用，等于什么都没上报。

    ⚠️ 「报告里没有这个键」与「这个键是空列表」必须**区分开**：前者是探测本身失效
    （上游契约改名 / 有人误删），后者才是「契约齐全」。第七路审计实测：旧写法
    `report.get(k) or []` 把两者混成一件事 —— 于是删掉 `probe_report` 里的
    `missing_reactions`，启动自检**一声不响**，而它修的恰恰就是「静默失灵」。
    """
    # 缺键清单从 `compat.PROBE_REPORT_KEYS` **派生**（第八路审计：这里是第三份手写字面量，
    # 删掉一项没有任何门禁看得见）。探测自身失效的路径（`cls is None`，报告里带 `error`）
    # 不算缺键 —— 那条路已经有一条更准确的告警。
    if "error" in report:
        absent = []
    else:
        absent = [key for key in _compat.PROBE_REPORT_KEYS if key not in report]
    violation = list(report.get("contract_violation") or [])
    if violation:
        logger.warning("[larkdeck] 能力探测报告的契约没对齐：缺 %s —— "
                       "`probe_report()` 与 `PROBE_REPORT_KEYS` 不同步", violation)
    if absent:
        logger.warning("[larkdeck] 能力探测报告缺少 %s —— 探测本身失效，"
                       "上游契约改名会在启动自检里静默漏报", absent)
    missing_callback = list(report.get("missing_callback") or [])
    missing_optional = list(report.get("missing_optional") or [])
    missing_signal = list(report.get("missing_signal") or [])
    missing_reactions = list(report.get("missing_reactions") or [])
    detail = (f"{report.get('adapter_class')} · "
              f"缺可选 {missing_optional or '无'} · 缺点击回调 {missing_callback or '无'}")
    if missing_callback:
        logger.warning("[larkdeck] 能力探测：%s —— 澄清按钮会静默失灵（点下去没反应）", detail)
    else:
        logger.info("[larkdeck] 能力探测：%s", detail)
    # 这两组的缺失都只会「静默失灵」，所以必须在启动时说出来（别等用户来报「怎么没变色」）
    if missing_signal:
        logger.warning("[larkdeck] 能力探测：官方 Feishu 适配器缺少 %s —— "
                       "`/stop` 之后卡片不会变成中止色（而且不会有别的提示）", missing_signal)
    # P1b：核心查找名的静态 best-effort 探测。True=在位，False=改名/缺失，None=未取证。
    # 不改任何行为，只在启动日志里把「/stop 后卡片可能不变色」的另一种失灵说清楚。
    core_lookup = report.get("core_interrupt_lookup")
    if core_lookup is False:
        logger.warning("[larkdeck] 能力探测：核心源码里找不到 "
                       "getattr(type(adapter), %r) 的查找点 —— `/stop` 后卡片可能不会变色",
                       _compat.CORE_INTERRUPT_LOOKUP)
    if missing_reactions:
        logger.warning("[larkdeck] 能力探测：官方 Feishu 适配器缺少 %s —— "
                       "`reactions: false` 会静默失效（「处理中」表情照旧）", missing_reactions)
    missing_display = list(report.get("missing_display_chrome") or [])
    if missing_display:
        logger.info("[larkdeck] 能力探测：父类没有 %s 扩展点；当前 own 正文不走该扩展点，"
                    "默认净化不受影响（legacy / 强制保留进度行需另验）", missing_display)


#: 我们自己的层用的名字（`LarkDeckMixin` 与 `merged_class()` 造出来的类名）。
_OUR_LAYER_NAMES = frozenset({ADAPTER_CLASS_NAME, LarkDeckMixin.__name__})


def _is_our_layer(klass: type) -> bool:
    """这个类（或它的 MRO 里）是不是**本插件自己叠的一层**。

    ⚠️ **不能只按对象同一性判**（R11-A6 的关键细节）：同一进程里插件的模块被重新加载过时，
    上一世代的 `LarkDeckMixin` 与这一世代的 `LarkDeckMixin` 是**两个不同的类对象**
    （模块被重新 `exec` 了）—— 只按 `is` 判就会**认不出旧层**，于是自套娃照旧发生。
    所以对象同一性 **或** 名字命中（`LarkDeckMixin` / 合并类名）都算。名字来自我们自己的代码，
    不涉及 Hermes 内部结构（不变量 4）。
    """
    names = _OUR_LAYER_NAMES
    try:
        for item in getattr(klass, "__mro__", ()):
            if item is LarkDeckMixin or getattr(item, "__name__", "") in names:
                return True
    except Exception:  # pragma: no cover - 防御性
        return False
    return False


def _official_base_class(cls: type) -> type:
    """把 `cls` 的 MRO 里**我们自己的层**剥掉，返回真正该被继承的那个类（R11-A6）。

    为什么需要它（**自套娃**）：第二世代的 `_discover_base_class()` 问注册表要「上一个工厂
    造出来的类」，而那时注册表里挂的是**第一世代的 `build_adapter`** ⇒ 拿回来的基类
    是第一世代的合并类。照旧写法再叠一层，MRO 会变成
    ``[第二世代合并, 第二世代混入, 第一世代合并, 第一世代混入, 官方…]``。
    后果不是「多一层」这么轻：**混入层里那些 `super().xxx()` 的回退路径会被执行两遍**
    （第二世代混入 → 第一世代混入 → 官方），而我们的回退路径全都是「真的去写一次卡 /
    真的去交还控制权」，也就是**同一帧写两次、状态改两遍**。

    `cls` 本身就是官方类时**原样返回**（等价于改之前的行为）。
    """
    try:
        for klass in cls.__mro__:
            if _is_our_layer(klass):
                continue
            return klass
    except Exception:  # pragma: no cover - 防御性：拿不到 MRO 就用原类（退回旧行为）
        logger.debug("[larkdeck] 剥不掉自己那一层，按原类处理", exc_info=True)
    return cls


def merged_class(base_cls: type) -> type:
    """给 ``base_cls`` 叠**一层** ``LarkDeckMixin``；按剥掉旧层之后的官方类缓存。

    ⚠️ 缓存键是**剥掉旧层之后**的那个类（`_official_base_class`）：两世代都问同一个官方类，
    各自得到「自己世代的混入 + 官方类」，既不会叠成两层，也不会跨世代共用代码。
    """
    official = _official_base_class(base_cls)
    if official is not base_cls:
        # A6：把「自套娃」这件事说出来。它**不是**致命错误（下面已经剥掉了），但它是
        # 「插件在同一进程里被加载两遍」最直接的信号 —— 没有这一行，那个事实只能靠
        # `Plugin discovery complete` 出现两次来推断（日志里很容易被淹没）。
        logger.warning("[larkdeck] 适配器基类已经是本插件叠过的（%s）—— 说明同一进程里"
                       "插件的模块被重新加载过（世代更替）；本次改为继承官方类 %s，"
                       "避免把混入层套两层（回退路径会被执行两遍）",
                       getattr(base_cls, "__name__", base_cls),
                       getattr(official, "__name__", official))
    merged = _MERGED_CLASSES.get(official)
    if merged is None:
        merged = type(ADAPTER_CLASS_NAME, (LarkDeckMixin, official), {"__module__": __name__})
        _MERGED_CLASSES[official] = merged
    return merged


def _discover_base_class(base_factory: Any, config: Any) -> type:
    """问出内置工厂造出来的**真实类**。按工厂缓存，所以每个进程只多造一个实例。"""
    cached = _BASE_CLASSES.get(base_factory)
    if cached is None:
        cached = type(base_factory(config))
        _BASE_CLASSES[base_factory] = cached
        logger.debug("[larkdeck] 官方 Feishu 适配器类 = %s.%s",
                     cached.__module__, cached.__qualname__)
    return cached


def build_adapter(base_factory: Any, config: Any) -> Any:
    """造一个「官方适配器 + 卡片层」实例。任何一步失败都退回父类适配器。

    为什么是**重新构造**而不是改 ``instance.__class__``
    --------------------------------------------------
    CPython 允许 ``obj.__class__ = Other`` 的前提之一是「新类的直接基类链与旧类一致」，
    而不只是内存布局一致。``type("X", (LarkDeckMixin, FeishuAdapter), {})`` 的直接基类是
    ``LarkDeckMixin``（不是 ``FeishuAdapter``），所以即使实例布局一模一样，赋值依然抛
    ``TypeError: __class__ assignment: ... object layout differs``。
    实测：``type("P", (Stub,), {})`` 可以赋值，``type("M", (Mixin, Stub), {})`` 不行。

    直接把子类构造出来没有这个约束，MRO 也干净（LarkDeckMixin 在 FeishuAdapter 之前，
    零参 ``super()`` 正常工作）。代价是首轮多造一个实例——它的 ``__init__`` 只读配置和
    去重文件，没有副作用，所以这个代价是可接受的。
    """
    # P1a：每次 build 先清掉旧快照 —— 若基类发现就抛，状态卡必须落到「未探测」，
    # 而不是展示上一世代/上一次的过时结论。探测结论只由本次 build 写入。
    PROBE_REPORT.clear()
    try:
        base_cls = _discover_base_class(base_factory, config)
    except Exception as exc:
        _remember_selfcheck(False, f"无法解析官方 Feishu 适配器类: {exc}")
        return base_factory(config)

    # 完整能力快照 —— 点击回调路径与可选接口**只有这里能看见**。
    # 缺了不阻断卡片，但必须在日志里留痕：这些名字官方一改，澄清按钮就静默失灵
    # （点下去没有任何反应，也不报错），没有别的地方会给出信号。
    # `adopted` 表示「覆盖层真的构造成功了」，不是「探测跑了」——用于状态卡区分
    # 「已接管」「必需接口缺失」「覆盖层构造失败」三种状态，避免把没做成的说成做成了。
    report = _compat.probe_report(base_cls)
    report["adopted"] = False
    PROBE_REPORT.clear()
    PROBE_REPORT.update(report)
    _log_probe_report(report)
    if not report.get("ok"):
        missing = ", ".join(str(x) for x in (report.get("missing_required") or []))
        _remember_selfcheck(False, "官方 Feishu 适配器缺少所需接口: " + (missing or "未知"))
        return base_factory(config)

    try:
        adapter = merged_class(base_cls)(config)
        adapter._ld_setup()
    except Exception as exc:  # 卡片层构造失败绝不能让飞书起不来
        _remember_selfcheck(False, f"卡片层构造失败: {exc}")
        logger.error("[larkdeck] 卡片层构造失败，退回官方 Feishu 适配器: %s", exc, exc_info=True)
        return base_factory(config)

    # 只有走到这里才算「覆盖层接管成功」；状态卡据此显示「已接管」，而不是「探测跑了」。
    report["adopted"] = True
    PROBE_REPORT.clear()
    PROBE_REPORT.update(report)

    logger.debug("[larkdeck] 已接管适配器: %s", [c.__name__ for c in type(adapter).__mro__[:3]])
    return adapter


def _ld_plugin_version() -> str:
    """从 ``plugin.yaml`` **现读**版本号；读不到返回 ``""``（**不编一个**）。

    为什么不用常量 / 不 import ``hermes_cli``：常量会与清单各自漂移；而这只是
    用户敲 ``/larkdeck`` 时读一次小文件，代价可以忽略。读不到就少显示一段 ——
    「少一段」永远比「报一个错的版本」好（报错的版本号会把排障带偏）。
    ⚠️ 但「少一段」**不能是静默的**（R9 审计低-2）：空串由 :func:`_ld_command_card`
    翻译成 i18n 的「版本读不到」，「少显示」与「读不到」在卡片上必须看得出区别。
    """
    try:
        with open(_PLUGIN_MANIFEST, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        logger.debug("[larkdeck] 读不到插件清单 %s（卡片会写「版本读不到」）", _PLUGIN_MANIFEST)
        return ""
    match = _PLUGIN_VERSION_RE.search(text)
    return match.group(1) if match else ""


def _probe_absent_keys(report: Dict[str, Any]) -> List[str]:
    """探测契约里缺失的键（**从唯一事实来源求差集**，不只信 `contract_violation`）。

    显示层必须自证：producer 回归时可能连 `contract_violation` 自己都不写了。
    """
    absent = [key for key in _compat.PROBE_REPORT_KEYS if key not in report]
    extras = report.get("contract_violation") or []
    if isinstance(extras, str):
        extras = [extras]
    for extra in extras:
        if str(extra) and str(extra) not in absent:
            absent.append(str(extra))
    return absent


def _probe_state_key(report: Dict[str, Any]) -> str:
    """探测结论 → i18n 键。判别顺序：缺键 > 必需接口 > 覆盖层构造 > 已接管。"""
    if not report or "error" in report:
        return "probe.none"
    if _probe_absent_keys(report):
        return "probe.incomplete"
    if not report.get("ok"):
        return "probe.blocked_required"
    if not report.get("adopted"):
        return "probe.blocked_build"
    return "probe.covered"


def _probe_state_label(report: Dict[str, Any]) -> str:
    """探测结论的**短标签**（供聚合诊断在一行里嵌入，不携带整句前缀）。"""
    key = _probe_state_key(report)
    return _i18n.t("probe.short_none" if key == "probe.none" else key)


def _ld_mark(ok: Any) -> str:
    """状态卡统一标记（V079）：✅ / ⚠️。所有分区共用同一处定义。"""
    return "✅ " if ok else "⚠️ "


def _probe_status_lines() -> List[str]:
    """`/larkdeck status` 的能力探测摘要（P1a；V079 改成逐项「标记 + 标签：值」）。

    数据只来自 `build_adapter()` 时存下的 `PROBE_REPORT` 快照 —— 命令路径**不重新探测**：
    那时接管用的基类可能已经不在了，而且探测不应在命令线程上做 IO。
    未探测 ⇒ 一行「○ 能力探测：未探测」；已探测 ⇒ 状态 / 适配器 / 会话归属 / 缺失接口 /
    信号契约 / 探测契约，覆盖 `compat.PROBE_REPORT_KEYS` 全部键。绝不写「正常」。
    """
    report = dict(PROBE_REPORT)
    state_key = _probe_state_key(report)
    if state_key == "probe.none":
        return ["○ " + _i18n.t("probe.none")]

    def _names(key: str) -> str:
        value = report.get(key)
        if not isinstance(value, (list, tuple)):
            return _i18n.t("probe.unknown")
        names = ", ".join(str(x) for x in value if str(x))
        return names or _i18n.t("probe.none_list")

    absent = _probe_absent_keys(report)
    version = str(report.get("hermes_version") or _i18n.t("probe.unknown"))
    adapter_class = str(report.get("adapter_class") or _i18n.t("probe.unknown"))
    session_ok = bool(report.get("session_attribution_ok"))
    lookup = report.get("core_interrupt_lookup")
    if lookup is True:
        lookup_state, lookup_ok = _i18n.t("probe.signal_ok"), True
    elif lookup is False:
        lookup_state, lookup_ok = _i18n.t("probe.signal_bad"), False
    else:
        lookup_state, lookup_ok = _i18n.t("probe.signal_unknown"), None
    # 缺失接口统一成一行摘要：全空写「无」，否则逐类列出（不把六个空括号都印出来）。
    gaps = []
    for label, key in (("必需", "missing_required"), ("可选", "missing_optional"),
                       ("点击", "missing_callback"), ("信号", "missing_signal"),
                       ("reactions", "missing_reactions"), ("chrome", "missing_display_chrome")):
        names = _names(key)
        if names != _i18n.t("probe.none_list"):
            gaps.append(f"{label}[{names}]")
    summary = " · ".join(gaps) if gaps else _i18n.t("probe.missing_none")
    contract = (_i18n.t("probe.contract_bad", keys=", ".join(absent))
                if absent else _i18n.t("probe.contract_ok"))
    signal_mark = _ld_mark(True) if lookup_ok is True else (
        "○ " if lookup_ok is None else _ld_mark(False))
    return [
        "✅ " + _i18n.t("probe.runtime", version=version),
        "✅ " + _i18n.t("probe.adapter", adapter=adapter_class),
        _ld_mark(session_ok) + _i18n.t(
            "probe.session", state=_i18n.t("probe.session_ok" if session_ok
                                           else "probe.session_bad")),
        _ld_mark(not gaps) + _i18n.t("probe.missing", summary=summary),
        signal_mark + _i18n.t("probe.signal", state=lookup_state),
        _ld_mark(not absent) + _i18n.t("probe.contract", contract=contract),
    ]


def _ld_diagnosis_lines() -> List[str]:
    """状态卡「能力与链路」区的逐项事实（P2 起用；V079 从两行长句拆成逐项行）。

    只报**本进程手上有证据的事实**，每项统一「✅/⚠️ + 标签：值」；没有异常也只列事实，
    **不写「正常」「健康」** —— 一个永远说健康的诊断与一个坏掉的诊断在卡上没有区别
    （`docs/internal/lessons.md` 推论 6）。运行/账本类事实在记录表里，不在这里重复。
    """
    try:
        report = dict(PROBE_REPORT)
        state_key = _probe_state_key(report)
        wired = sum(1 for hook_name, ok in HOOKS.items()
                    if ok and hook_name not in _HOOK_EXTRA_NAMES)
        total = len(_hooks.SUBSCRIPTIONS)
        command_ok = bool(COMMAND.get("registered"))
        generation = int(_panel.load_seq())
        latest = int(_panel.latest_load_seq())
        return [
            _ld_mark(state_key == "probe.covered") + _i18n.t(
                "diag.item_probe", value=_probe_state_label(report)),
            _ld_mark(wired == total) + _i18n.t(
                "diag.item_hooks", wired=wired, total=total),
            _ld_mark(command_ok) + _i18n.t(
                "diag.item_command",
                value=_i18n.t("diag.command_ok" if command_ok else "diag.command_bad")),
            _ld_mark(generation == latest) + _i18n.t(
                "diag.item_generation", gen=generation, latest=latest),
        ]
    except Exception as exc:
        # ⚠️ 不许静默少行（R9 低-2 同源）：聚合失败必须让用户在卡上看到，
        # 否则「聚合行不见了」与「一切正常」在用户眼里一样。
        # 日志只记异常**类型名**：病态异常对象的 `__str__` 可能在 logger 格式化时再抛，
        # 那会把「诊断失败」升级成「命令处理器穿透」（审计 A6）。
        logger.warning("[larkdeck] 聚合诊断渲染失败: %s", type(exc).__name__, exc_info=True)
        try:
            reason = str(exc)
        except Exception:
            reason = _i18n.t("cmd.failed_no_reason")
        return [_i18n.t("diag.failed", error=reason)]


#: ``_ld_show_reasoning_state()["source"]`` → 状态行里的「为什么」文案。
_REASONING_DETAIL_KEYS = {
    "explicit": "diag.reasoning_detail_explicit",
    "hermes-off": "diag.reasoning_detail_hermes_off",
    "hermes-unreadable": "diag.reasoning_detail_hermes_unreadable",
    "no-deltas": "diag.reasoning_detail_no_deltas",
    "deltas-unreadable": "diag.reasoning_detail_deltas_unreadable",
    "hermes-on": "diag.reasoning_detail_hermes_on",
}


def _ld_expiry_diag_line() -> str:
    """`status --detail` 用：本进程里「元素通道到期 ⇒ 续命 / 降级」的回合数（v0.7.22）。

    为什么要这一行：续命成功后用户**看不出**发生过什么（这正是设计目标），唯一线索是日志，
    而日志是 60 秒限流的。`--detail` 是「我要排查」的场景，必须能一眼看到有没有发生过。
    没有记录返回空串（不渲染空行）。
    """
    try:
        streams = getattr(LarkDeckMixin, "_ld_streams", None)
        if not isinstance(streams, dict) or not streams:
            return ""
        revived = degraded = 0
        for state in list(streams.values()):
            if not isinstance(state, dict):
                continue
            if state.get("ck_expired_code"):
                revived += 1
            if state.get("ck_degrade") or state.get("engine_stamp") == "degraded":
                degraded += 1
        if not revived and not degraded:
            return ""
        return _i18n.t("cmd.expiry_diag", revived=revived, degraded=degraded)
    except Exception:      # pragma: no cover - 诊断行绝不许把命令搞失败
        return ""


def _ld_reasoning_diag_line() -> str:
    """`/larkdeck status` 的推理显示行：开/关 + 模式 + 为什么（绝不抛）。"""
    try:
        state = _ld_show_reasoning_state()
        source = str(state.get("source") or "")
        detail = _i18n.t(_REASONING_DETAIL_KEYS.get(source, _REASONING_DETAIL_KEYS["explicit"]))
        line = _i18n.t(
            "diag.reasoning",
            state=_i18n.t("diag.reasoning_on" if state.get("enabled")
                          else "diag.reasoning_off"),
            mode=str(state.get("mode") or "auto"),
            detail=detail,
        )
        # 只有「本可显示却被数据源挡住 / 读不到数据源」才值得预警；显式关和 Hermes 自己关
        # 都是用户意图，不加 ⚠️（加了会与真正的故障混淆，违背本诊断卡的口径）。
        if source in ("no-deltas", "deltas-unreadable", "hermes-unreadable"):
            return "⚠️ " + line
        return line
    except Exception as exc:              # pragma: no cover - 防御性
        logger.warning("[larkdeck] 推理显示诊断渲染失败: %s", type(exc).__name__, exc_info=True)
        return _i18n.t("diag.reasoning", state=_i18n.t("diag.reasoning_off"),
                       mode="auto", detail=str(exc) or _i18n.t("cmd.failed_no_reason"))


# --------------------------------------------------------------------------- #
# P2 `/larkdeck config`：只读视图 + 官方 ctx.get_config() 热刷新。
# ⚠️ 审计 security B1 后**没有聊天侧写入命令**：写配置走官方 Hermes CLI / 配置文件，
# 再用 `config reload` 刷新。插件从不直接写宿主 config.yaml，也不保存 ctx.set_config。
# --------------------------------------------------------------------------- #
def _official_cfg_getter() -> Any:
    getter = PLUGIN_CTX.get("get_config")
    return getter if callable(getter) else None


def _cfg_canonical(value: Any) -> str:
    """配置值比较用（诊断「官方文件与本进程内存是否分叉」）。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except Exception:
        return repr(value)


def _cfg_text(value: Any) -> str:
    """配置值上卡前的短文本（单行、有界；预览不是倾倒）。"""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False)
        except Exception:
            text = repr(value)
    text = str(text).replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return text if len(text) <= 80 else text[:77] + "..."


def _ld_config_show() -> str:
    """只读视图：每个键的**本进程生效值** + 来源（env / 官方 settings / 默认）。

    另外对「官方 settings 已改、本进程内存还是旧值」给一行显式提示（必须 `/larkdeck
    config reload` 才会换血）—— 这正是「配置刷新」要解决的那个静默窗口。
    """
    getter = _official_cfg_getter()
    official: Dict[str, Any] = {}
    read_errors: List[str] = []
    if getter:
        for key in _DEFAULTS:
            try:
                value = getter(key, None)
            except Exception:
                read_errors.append(key)
            else:
                if value is not None:
                    official[key] = value
    lines = [_i18n.t("config.header")]
    if not getter:
        lines.append(_i18n.t("config.no_reader"))
    for key in sorted(_DEFAULTS):
        default = _DEFAULTS[key]
        env = os.environ.get("LARKDECK_" + key.upper())
        env_active = env is not None and env.strip() != ""
        if env_active:
            source = _i18n.t("config.source_env")
        elif key in official:
            source = _i18n.t("config.source_official")
        else:
            source = _i18n.t("config.source_default")
        value = _cfg_raw(key, default)
        note = ""
        # ⚠️ 判据必须与 source 的非空判断一致（审计 A5）：`LARKDECK_THEME=""` 在 `_cfg_raw`
        # 里等效「未设」，如果用 `env is None` 判 note，官方已变时提示会静默消失。
        if (key in official and not env_active
                and _cfg_canonical(value) != _cfg_canonical(official[key])):
            note = " " + _i18n.t("config.needs_reload")
        lines.append(_i18n.t("config.item", name=key, value=_cfg_text(value),
                             source=source, note=note))
    if read_errors:
        lines.append(_i18n.t("config.read_errors", keys=", ".join(sorted(read_errors))))
    return "\n".join(lines)


def _ld_config_reload() -> str:
    """从官方 `ctx.get_config()` **重新读取全部键**并替换内存配置（只读路径）。

    **异常时全有全无**：任何一个键读取抛异常 ⇒ 整次刷新取消、内存保持原样，不会留下
    「读了一半」的配置。⚠️ 这**不是文件系统事务**：官方 `get_config` 每个键都是一次独立的
    `load_config_readonly()`，外部进程在读取过程中原子替换配置/并发写时，可能读到跨代的
    混合快照（本函数只能保证异常时不改内存，不能锁住官方读取）。需要强一致时请先停止
    外部写入再做 reload。
    """
    getter = _official_cfg_getter()
    if not getter:
        return _i18n.t("config.reload_no_reader")
    found: Dict[str, Any] = {}
    errors: List[str] = []
    for key in _DEFAULTS:
        try:
            value = getter(key, None)
        except Exception:
            errors.append(key)
        else:
            if value is not None:
                found[key] = value
    if errors:
        return _i18n.t("config.reload_failed", keys=", ".join(sorted(errors)))
    previous = {key: _CONFIG.get(key, _DEFAULTS[key]) for key in _DEFAULTS}
    fresh = dict(_DEFAULTS)
    fresh.update(found)
    try:
        _CONFIG.clear()
        _CONFIG.update(fresh)
        _apply_metrics_config()
    except Exception as exc:
        _CONFIG.clear()
        _CONFIG.update(previous)
        try:
            _apply_metrics_config()
        except Exception:                       # pragma: no cover - 防御性回滚
            logger.debug("[larkdeck] 配置刷新回滚后仍无法应用指标配置", exc_info=True)
        try:
            reason = str(exc)
        except Exception:
            reason = _i18n.t("cmd.failed_no_reason")
        return _i18n.t("config.reload_apply_failed", error=reason)
    changed = [key for key in sorted(_DEFAULTS)
               if _cfg_canonical(previous[key]) != _cfg_canonical(fresh[key])]
    result = _i18n.t("config.reload_ok", n=len(changed),
                     keys=", ".join(changed) or _i18n.t("config.none"))
    # ⚠️ 环境变量优先：reload 成功 ≠ 这些键的本进程生效值变了（审计 C3/L2）。
    shadowed = [key for key in sorted(_DEFAULTS)
                if (os.environ.get("LARKDECK_" + key.upper()) or "").strip()]
    if shadowed:
        result += "\n" + _i18n.t("config.reload_env_shadowed", keys=", ".join(shadowed))
    return result


def _ld_config_card(raw_args: str) -> str:
    """`/larkdeck config [show|reload]` 的分发（**只读**；写入入口已按安全审计移除）。"""
    text = str(raw_args or "").strip()
    if not text:
        return _ld_config_show()
    head = text.split(maxsplit=1)
    action = head[0].strip().lower()
    if action in ("show", "list"):
        return _ld_config_show()
    if action in ("reload", "refresh"):
        return _ld_config_reload()
    if action in ("set", "write"):
        # 明确说「不提供聊天侧写入」，而不是含糊地报「不认识」：用户要的是知道怎么做。
        return _i18n.t("config.read_only_set")
    return "\n".join([_i18n.t("config.unknown_action", arg=action), _i18n.t("cmd.help")])


def _ld_status_split(line: str) -> "tuple[str, str, str]":
    """把「标签：值」拆成 (标签, 分隔符, 值)；拆不出来时标签为空、整行当值（V079）。"""
    for sep in ("：", ": "):
        idx = line.find(sep)
        if 0 < idx <= 28:
            return line[:idx], sep, line[idx + len(sep):]
    return "", "", line


def _ld_status_bullet(line: str) -> str:
    """分节里的一条：标签加粗；带 ⚠️ 的标签标红（事实文本本身一个字节不动）。

    ⚠️ 标红时不套加粗：`<font>` 里再放 `**` 是两层嵌套，不同客户端对嵌套的容忍度
    不一致；宁可只上色，也不要让用户看到裸露的 `**`。
    """
    label, sep, value = _ld_status_split(line)
    if not label:
        return f"- {line}"
    if label.startswith("⚠️"):
        return f"- <font color='red'>{label}</font>{sep}{value}"
    return f"- **{label}**{sep}{value}"


#: 状态行行首的统一标记（V079）；去掉它才能拿**裸标签**去匹配。
_LD_STATUS_MARKS = ("✅ ", "⚠️ ", "○ ", "🕒 ")

#: `/larkdeck status --detail` 的展开开关（V080）；裸 `status` 仍然只给运行概览。
_LD_STATUS_DETAIL_TOKENS = ("--detail", "-d", "--verbose", "-v", "detail", "verbose")


def _ld_status_unmark(text: str) -> str:
    """去掉状态行行首的统一标记，返回裸标签（或裸值）。"""
    for mark in _LD_STATUS_MARKS:
        if text.startswith(mark):
            return text[len(mark):]
    return text


def _ld_status_find(lines: List[str], key: str) -> Optional["tuple[str, str, str]"]:
    """按 i18n 模板的**裸标签**在状态行里找一条：返回 (标记, 裸标签, 值)。

    找不到返回 ``None`` —— 调用方必须退回完整视图，而不是静默少一行（R9 低-2）。
    行的标记由 :func:`_ld_status_unmark` 剥掉，所以带不带 ✅/○ 都能匹配。
    """
    template_label, _sep, _value = _ld_status_split(_i18n.t(key))
    want = _ld_status_unmark(template_label)
    for line in lines:
        label, _sep2, value = _ld_status_split(line)
        bare = _ld_status_unmark(label)
        if bare == want:
            mark = label[:len(label) - len(bare)]
            return mark, bare, value
    return None


def _ld_status_short_value(value: str) -> str:
    """精简视图的单元格：只留计数本身，原因 / 明细留给 `--detail` 与日志。"""
    head = value.split("（", 1)[0].strip()
    return head or value


def _ld_status_short_markdown(*, header: str, scope: str, diagnosis: List[str],
                              reasoning: str, records: List[str]) -> Optional[str]:
    """默认 `/larkdeck status` 的运行概览（V080）：七行表格，只给结论。

    值全部取自 :func:`_ld_diagnosis_lines` / :func:`_ld_reasoning_diag_line` /
    ``context.status_lines()`` 的**同一份原文**（这里只挑行、截断括号里的细节，不改读数）；
    适配器 / 契约 / 世代 / 失败原因 / 错误码明细不进卡面 —— 它们写进日志，由
    `status --detail` 展开。

    返回 ``None`` = 某条应有的事实没解析出来；调用方退回完整视图。宁可长一点，
    也不静默少一行。
    """
    probe = _ld_status_find(diagnosis, "diag.item_probe")
    hooks = _ld_status_find(diagnosis, "diag.item_hooks")
    reason = _ld_status_find([reasoning], "diag.reasoning")
    written = (_ld_status_find(records, "status.frame_ok")
               or _ld_status_find(records, "status.frame_ok_none"))
    failed = (_ld_status_find(records, "status.frame_fail")
              or _ld_status_find(records, "status.frame_fail_none"))
    fallback = (_ld_status_find(records, "status.fallback")
                or _ld_status_find(records, "status.fallback_none"))
    codes = (_ld_status_find(records, "status.codes")
             or _ld_status_find(records, "status.codes_none"))
    uptime = _ld_status_find(records, "status.uptime")
    if not all((probe, hooks, reason, written, failed, fallback, codes, uptime)):
        return None
    # 推理行**只有**「本可显示却被挡住」才自带 ⚠️；显式开关没有标记，这里按状态补一个中性的。
    if reason[0]:
        reason_mark = reason[0]
    elif reason[2].startswith(_i18n.t("diag.reasoning_on")):
        reason_mark = "✅ "
    else:
        reason_mark = "○ "
    fail_mark = failed[0] if failed[0].startswith("⚠️") else (
        fallback[0] if fallback[0].startswith("⚠️") else "✅ ")
    rows = [
        ("status.short_takeover", probe[0] + probe[2]),
        ("status.short_hooks", hooks[0] + hooks[2]),
        ("status.short_reasoning", reason_mark + reason[2].split(" · ")[0]),
        ("status.short_last_write", written[0] + _ld_status_short_value(written[2])),
        ("status.short_failures",
         fail_mark + _ld_status_short_value(failed[2]) + " / "
         + _ld_status_short_value(fallback[2])),
        ("status.short_codes", codes[0] + _ld_status_short_value(codes[2])),
        ("status.short_uptime", uptime[0] + uptime[2]),
    ]
    out: List[str] = [
        f"**{header}**", "", f"> {scope}", "",
        f"| {_i18n.t('status.col_item')} | {_i18n.t('status.col_value')} |",
        "| --- | --- |",
    ]
    for label_key, value in rows:
        label = _i18n.t(label_key)
        cell = (f"<font color='red'>{label}</font>" if value.startswith("⚠️")
                else f"**{label}**")
        out.append(f"| {cell} | {value.replace('|', chr(92) + '|')} |")
    out += ["", f"> {_i18n.t('status.short_hint')}"]
    return "\n".join(out)


def _ld_log_status_snapshot(header: str, diagnosis: List[str], probe: List[str],
                            records: List[str]) -> None:
    """把命令卡**不展示**的技术细节写进日志（V080）：默认卡只给结论，排障读 agent.log。

    只记事实原文（与卡上同源），不记 markdown 版式；日志失败绝不影响命令。
    """
    try:
        logger.info("[larkdeck] status 快照：%s", header)
        for label, lines in (("诊断", diagnosis), ("探测", probe), ("记录", records)):
            try:
                joined = " ｜ ".join(str(x) for x in lines)
            except Exception:
                joined = "<unreadable>"
            logger.info("[larkdeck] status %s：%s", label, joined)
    except Exception:  # pragma: no cover - 防御性：日志不许拖垮命令
        logger.debug("[larkdeck] status 技术细节写日志失败", exc_info=True)


def _ld_status_markdown(*, header: str, scope: str, diagnosis: List[str],
                        probe: List[str], records: List[str]) -> str:
    """把状态行的**事实文本**排成有层级的 markdown 卡（V079）。

    纯展示层：不改任何读数、不写「正常」；记录表里标签与值都保持 ``status_lines()``
    的原文（测试会按标签 / 值逐条核对「一条都没少」，所以这里不许改写数据）。
    """
    out: List[str] = [f"**{header}**", "", f"> {scope}", ""]
    if diagnosis:
        out += [f"**{_i18n.t('status.section_diag')}**", ""]
        out += [_ld_status_bullet(x) for x in diagnosis] + [""]
    if probe:
        # 能力探测行**保持原文**（不再拆标签加粗）：这一段的判据大量依赖整句可读，
        # 加粗会在「能力探测：」中间插入 ** 而把既有断言拆断（V079 实测踩到）。
        out += [f"**{_i18n.t('status.section_probe')}**", ""]
        out += [f"- {x}" for x in probe] + [""]
    if records:
        out += [f"**{_i18n.t('status.section_records')}**", "",
                f"| {_i18n.t('status.col_item')} | {_i18n.t('status.col_value')} |",
                "| --- | --- |"]
        for line in records:
            label, _sep, value = _ld_status_split(line)
            cell = label.replace("|", "\\|") or "—"
            if label.startswith("⚠️"):
                cell = f"<font color='red'>{cell}</font>"
            escaped = value.replace("|", "\\|")
            out.append(f"| {cell} | {escaped} |")
        out += ["", f"> {_i18n.t('status.note_frames')}"]
    out += ["", "---", _i18n.t("status.tip")]
    return "\n".join(out)


def _ld_command_card(raw_args: str) -> str:
    """``/larkdeck [status|config|help]`` 的处理器（**模块级函数**：命令 API 要的是可调用对象）。

    返回值是 markdown 文本，由核心发回 —— 那条路径经过我们的 ``send()``，
    所以它自动成一张卡；这里只管「写什么」，不碰卡片 JSON。

    纪律：
      * **绝不抛** —— 抛出去会把「查一次状态」变成用户侧的错误提示；读不到就如实写读不到；
      * **只报有证据的事** —— 没记录就写「无记录」（见 :func:`larkdeck.core.context.status_lines`）；
      * **写明飞书网关里生成期间会被排队**（CLI / TUI 里可直接执行）—— 命令派发挂核心 idle 路径；
      * **写明数字是进程级累计** —— 多会话并发时它含**别的会话**的那部分（见下面那句口径说明）；
      * **config 默认只读** —— `/larkdeck config` 与 `config reload` 都只读；聊天侧没有写入
        命令（安全审计 B1：handler 拿不到发送者身份，进程级开关无法授权）。写配置走官方
        Hermes CLI / 配置文件，再用 `config reload` 热刷新。
      * **默认只给结论**（V080）—— 技术细节（适配器 / 契约 / 世代 / 失败原因 / 错误码）
        写进日志，`status --detail` 才展开完整诊断。
    """
    try:
        raw = str(raw_args or "").strip()
        arg = raw.lower()
        if arg in ("help", "-h", "--help"):
            return _i18n.t("cmd.help")
        head = raw.split(maxsplit=1)
        token = head[0].lower() if head else ""
        tail = head[1].strip().lower() if len(head) > 1 else ""
        if token == "config":
            return _ld_config_card(head[1] if len(head) > 1 else "")
        detail = token in _LD_STATUS_DETAIL_TOKENS
        if token == "status":
            if tail:
                if tail not in _LD_STATUS_DETAIL_TOKENS:
                    # 静默忽略尾巴 = 用户以为开了详细视图其实没开（不许）。
                    return "\n".join([_i18n.t("cmd.unknown", arg=raw),
                                      _i18n.t("cmd.help")])
                detail = True
        elif token != "":
            return "\n".join([_i18n.t("cmd.unknown", arg=arg), _i18n.t("cmd.help")])
        version = _ld_plugin_version()
        # ⚠️ 读不到清单**不许静默**（R9 审计低-2）：以前 `version` 为空串时版本段整段消失，
        # 卡片看起来和「一切正常」一模一样 —— 而「读不到就说读不到」正是本卡片的纪律
        #（与「没记录就写无记录」同源）。所以空串在这里翻译成 i18n 的「版本读不到」。
        name = "🃏 larkdeck v" + (version or _i18n.t("cmd.version_unknown"))
        wired = sum(1 for hook_name, ok in HOOKS.items()
                    if ok and hook_name not in _HOOK_EXTRA_NAMES)
        transport = LarkDeckMixin._ld_transport()
        header_short = _i18n.t("cmd.header_short", name=name, transport=transport)
        header = _i18n.t("cmd.header", name=name, transport=transport,
                         wired=wired, total=len(_hooks.SUBSCRIPTIONS))
        # ⚠️ **口径说明必须进卡**（R9 审计中-4）：这三条记录和页脚指标一样是**进程级全局**
        # （`context._STATUS` 是模块级 dict），多会话并发时「累计 42 条消息 / 118 次写卡」
        # 里可能大部分来自**别的会话**，而「最近写卡失败：1 次 · <原因>」也可能是别人的失败。
        # 不说清楚，用户会拿别人的失败去查自己的卡 —— 正是本轮要消灭的「静默误诊」。
        # 放在**数据行之上**（不是之后）：用户是从上往下读的，先看到口径再看到数字才不会误解；
        # 而且它在三行全是「无记录」时也在（那种时刻同样需要知道这些数是全进程的）。
        # V080：同一份读数分别渲染两个视图 —— 默认（表格七行）与 `--detail`（完整诊断）。
        # 无论哪个视图，技术细节都先进日志，排障不依赖用户截图。
        scope = _i18n.t("cmd.scope")
        diagnosis = _ld_diagnosis_lines() + [_ld_reasoning_diag_line()]
        # v0.7.22：到期/续命证据**只进 `--detail`**（默认视图逐字有断言，且它属于机制细节）。
        _expiry_line = _ld_expiry_diag_line()
        probe = _probe_status_lines()
        records = _context.status_lines()
        _ld_log_status_snapshot(header_short, diagnosis, probe, records)
        # V085：有同名目录在遮蔽（或无法判定）时**置顶一行**。默认视图只给结论与出路，
        # 机制句进 `--detail` 与日志（V080：不把内部机制堆给默认视图）。
        _shadow_prefix = _ld_shadow_card_line(detail=detail)
        if _shadow_prefix:
            _shadow_prefix += "\n\n"
        if not detail:
            short = _ld_status_short_markdown(
                header=header_short,
                scope=scope,
                diagnosis=diagnosis,
                reasoning=diagnosis[-1],
                records=records,
            )
            if short is not None:
                return _shadow_prefix + short
            # 解析不出某条应有的事实时**退回完整视图**：宁可长一点，也不静默少一行。
        return _shadow_prefix + _ld_status_markdown(
            header=header,
            scope=scope,
            # 只在完整视图里补那一行（空串由 `_ld_status_markdown` 自行忽略）
            diagnosis=diagnosis + ([_expiry_line] if _expiry_line else []),
            probe=probe,
            records=records,
        )
    except Exception as exc:  # pragma: no cover - 防御性：处理器绝不能抛
        # 日志只记类型名（A6）：`%s` 直接格式化病态异常会在 logger 里再抛一次。
        logger.warning("[larkdeck] `/larkdeck` 状态读取失败: %s", type(exc).__name__,
                       exc_info=True)
        # ⚠️ 兜底里的 `str(exc)` **自己也会抛**（R9 审计低-4：`__str__` 抛异常的异常，
        # 例如 `raw = str(raw_args)` 抛出的那个；外层 except 再 `str(exc)` 一次就穿透了）。
        # 穿透的后果是「用户什么也看不到」（核心只记一条 WARNING）—— 又一处静默。
        # 所以这里再兜一层：读不出原因就如实写「读不出原因」，绝不假装成功。
        try:
            reason = str(exc)
        except Exception:  # pragma: no cover - 只有病态异常对象会走到
            reason = _i18n.t("cmd.failed_no_reason")
        return _i18n.t("cmd.failed", error=reason)


def _log_standalone_client_fallback_once() -> None:
    """standalone client 建不出来导致回落内置时的限流告警（绝不静默降级）。"""
    now = time.monotonic()
    if now - getattr(_log_standalone_client_fallback_once, "_at", 0.0) < 60.0:
        return
    _log_standalone_client_fallback_once._at = now  # type: ignore[attr-defined]
    logger.warning("[larkdeck] standalone 适配器的 SDK client 建不出来 —— cron / send_message "
                   "本次投递回落内置 sender（用户可能收到纯文本而不是卡片）")


def _make_standalone_sender(factory: Any, fallback: Any) -> Any:
    """构造 `standalone_sender_fn`：让 cron / `send_message` 的无网关进程也走卡片层。

    官方 `PlatformEntry.standalone_sender_fn` 的契约是异步发一条文本：
    ``(pconfig, chat_id, message, *, thread_id, media_files, force_document) -> dict``。
    内置实现自己 new 一个**官方** ``FeishuAdapter``（不走我们的子类）⇒ cron 投递永远只有纯文本；
    这里把它换成先经 ``factory`` 构造我们的合并适配器，再调 ``adapter.send()``（卡片 + fail-open
    到内置纯文本）。**媒体附件仍回落到内置 sender**：上传/文档车道不在 Phase 3 范围内，
    静默丢掉附件比多一条纯文本更糟。

    纪律：
      * 只走官方 `register_platform(..., standalone_sender_fn=...)` 字段；SDK client 的初始化
        依赖官方私有名，已按不变量 3 集中封进 `compat.ensure_standalone_client()`；
      * 任何一步异常 / client 建不出来都**先回落内置 sender**（不丢消息），
        内置也没有才返回 ``{"error": ...}``，绝不抛进 cron 调度器；
      * 返回结构与内置实现同形，调用方（`send_message_senders`）无需分支。
    """
    async def _send(pconfig: Any, chat_id: str, message: str, *,
                    thread_id: Optional[str] = None,
                    media_files: Optional[list] = None,
                    force_document: bool = False) -> Dict[str, Any]:
        async def _fallback(reason: str = "") -> Dict[str, Any]:
            if callable(fallback):
                try:
                    return await fallback(pconfig, chat_id, message, thread_id=thread_id,
                                          media_files=media_files, force_document=force_document)
                except Exception as exc:
                    return {"error": f"larkdeck standalone fallback failed: {type(exc).__name__}"}
            return {"error": reason or "larkdeck standalone sender unavailable"}

        media = list(media_files or [])
        if media:
            # 媒体附件不在本阶段内：整条交给内置 sender（不静默丢附件）。
            return await _fallback("larkdeck standalone media fallback unavailable")
        if not str(message or "").strip():
            return {"error": "No deliverable text or media remained after processing MEDIA tags"}
        try:
            adapter = factory(pconfig)
        except Exception as exc:
            return await _fallback(f"larkdeck standalone adapter build failed: {type(exc).__name__}")
        # ⚠️ 官方 __init__ 不建 SDK client；没有它 adapter.send() 会直接返回
        # `SendResult(success=False, error='Not connected')`（审计 P3 真机复现的 blocker）。
        if _compat.ensure_standalone_client(adapter) is None:
            _log_standalone_client_fallback_once()
            return await _fallback("larkdeck standalone SDK client unavailable")
        try:
            result = await adapter.send(
                chat_id, str(message or ""),
                metadata=({"thread_id": thread_id} if thread_id else None))
        except Exception as exc:
            return {"error": f"larkdeck standalone send failed: {type(exc).__name__}"}
        if not getattr(result, "success", False):
            return {"error": f"Feishu send failed: {getattr(result, 'error', 'unknown')}"}
        return {"success": True, "platform": PLATFORM_NAME, "chat_id": chat_id,
                "message_id": getattr(result, "message_id", "") or ""}

    return _send


def _resolve_builtin_platform_entry(platform_registry: Any, platform_entry_cls: Any) -> Any:
    """Resolve the official Feishu platform entry without tripping a deferred-loader deadlock.

    Hermes 0.21.4 registered bundled platforms as deferred registry loaders. Calling
    ``platform_registry.get()`` from a plugin-load deadline worker makes that loader take the
    discovery RLock which the sweep's main thread holds while it joins this very worker ⇒
    mutual wait until ``plugins.load_timeout_seconds`` fires and the takeover is dropped.
    Hermes 1.0 moves Feishu to an independent plugin; the manifest dependency gives that
    plugin's concrete registry entry the same helper without importing plugin internals.
    Three cases:
      * a concrete entry (old Hermes / warm registry) is reused as-is;
      * a deferred loader is bypassed by importing the bundled module directly
        (``compat.capture_bundled_platform_registration()``) and building the same
        PlatformEntry the loader would have published;
      * neither state is observable (pre-0.21.4 registry without snapshot API) ⇒ fall back
        to ``get()``, which is safe there because no deferred platform exists to resolve.
    """
    snapshot = getattr(platform_registry, "snapshot_registration", None)
    if callable(snapshot):
        scope = None
        try:
            scope = platform_registry.current_scope_key()
        except Exception:
            pass
        try:
            current, deferred = snapshot(PLATFORM_NAME, scope=scope)
        except TypeError:  # older signature without the scope keyword
            current, deferred = snapshot(PLATFORM_NAME)
        if current is not None and getattr(current, "adapter_factory", None) is not None:
            logger.debug("[larkdeck] 内置 '%s' 已是具体 entry，直接复用", PLATFORM_NAME)
            return current
        if deferred is not None:
            captured = _compat.capture_bundled_platform_registration()
            if captured:
                try:
                    entry = platform_entry_cls(**captured)
                except Exception as exc:
                    logger.warning("[larkdeck] 捕获内置 '%s' 注册参数后构造 entry 失败: %s",
                                   PLATFORM_NAME, exc)
                else:
                    logger.info("[larkdeck] 内置 '%s' 为 deferred，已直接导入 bundled 模块捕获完整 entry",
                                PLATFORM_NAME)
                    return entry
            # Do NOT fall back to get() here: that is the exact deferred-loader deadlock.
            logger.error("[larkdeck] 内置 '%s' 为 deferred 且直接导入捕获失败；"
                         "拒绝走会死锁的 registry.get()", PLATFORM_NAME)
            return None
    return platform_registry.get(PLATFORM_NAME)


def register(ctx: Any) -> None:
    """插件入口：抢占 ``feishu`` 平台名，并把卡片层叠到官方适配器上。"""
    try:
        from dataclasses import fields as _dc_fields

        from gateway.platform_registry import PlatformEntry, platform_registry
    except Exception as exc:  # pragma: no cover - 只可能在非 Hermes 环境触发
        _remember_selfcheck(False, f"无法导入 Hermes 平台注册表: {exc}")
        return

    # 0) 读官方插件配置（plugins.entries.larkdeck.settings.*）—— 环境变量仍优先。
    #    同时把官方 ctx 的配置读写方法记进共享盒子：`/larkdeck config` 与 `config reload`
    #    可能要跨模块世代执行，句柄必须与 `PROBE_REPORT` 一样是进程级共享的。
    _remember_plugin_ctx(ctx)
    _apply_ctx_settings(ctx)

    # 1) 解析内置 feishu。⚠️ 不能直接 get()：0.21.4 的 bundled 平台是 deferred loader，
    #    在插件加载 worker 里触发它会和主线程的 discovery RLock 互等（见 helper 注释）。
    try:
        builtin = _resolve_builtin_platform_entry(platform_registry, PlatformEntry)
    except Exception as exc:
        _remember_selfcheck(False, f"解析内置 '{PLATFORM_NAME}' 平台失败: {exc}")
        return
    if builtin is None or getattr(builtin, "adapter_factory", None) is None:
        _remember_selfcheck(False, f"没有找到官方 '{PLATFORM_NAME}' 适配器工厂")
        return
    base_factory = builtin.adapter_factory

    # 2) 工厂：先造内置实例，再叠卡片层。任何能力缺失都原样返回，绝不弄坏飞书。
    def _factory(config: Any) -> Any:
        return build_adapter(base_factory, config)

    # 3) 透传内置 entry 的**全部**元数据字段 —— `register_platform` 是**整条替换** entry
    #    （不合并），所以「少传一个字段」不是「退回默认值」，而是**把这个能力关掉**。
    #    ⚠️ 这里以前是一份**手写 8 键清单**，实测漏了三个有害的（第十二路审计的可行性那一轮）：
    #      * `standalone_sender_fn` ⇒ `tools/send_message_senders.py:319` 直接报
    #        「plugin not registered or missing standalone_sender_fn」，**cron 在没有常驻网关
    #        的进程里投递会失败**，`send_message` 工具同理；
    #      * `max_message_length=8000` ⇒ `gateway/run_turn_runner.py:431` 读它做智能分块，
    #        丢掉后长回复不再按 8000 切分；
    #      * `apply_yaml_config_fn` ⇒ `feishu.allow_bots` 这类 YAML→env 桥**静默失效**。
    #    所以键集改成**从 dataclass 字段派生**：只排除「身份/覆盖类」字段（那些必须由我们
    #    自己给值），其余一律照抄。新增字段时自动跟随，不会再出现「升级后静默丢能力」。
    #    门禁：`tests/check_override.py` 拿注册前后的 entry **逐字段比对**，漏一个即红。
    #    ⚠️ P3 的唯一**有意覆盖**字段是 `standalone_sender_fn`：官方内置 sender 自己 new
    #    官方适配器 ⇒ cron / 无网关进程只能收到纯文本；我们换成经 `_factory` 的卡片 sender
    #    （媒体附件仍回落内置），因此 check_override 对这一个字段的判据是「可调用 + 非内置同名」。
    passthrough: Dict[str, Any] = {}
    builtin_standalone = getattr(builtin, "standalone_sender_fn", None)
    for field in _dc_fields(PlatformEntry):
        if field.name in _IDENTITY_ENTRY_FIELDS:
            continue
        value = getattr(builtin, field.name, None)
        if value is None or value == [] or value == "":
            continue                      # 内置也没设 ⇒ 不必显式传（传了也是默认值）
        passthrough[field.name] = value
    try:
        passthrough["standalone_sender_fn"] = _make_standalone_sender(
            _factory, builtin_standalone)
    except Exception as exc:  # pragma: no cover - 防御性：构造不出就退回内置
        logger.warning("[larkdeck] 构造 cron 卡片发送器失败，退回内置：%s",
                       type(exc).__name__)

    handle = ctx.register_platform(
        name=PLATFORM_NAME, label=LABEL, adapter_factory=_factory,
        check_fn=builtin.check_fn, **passthrough,
    )
    if handle is None:
        _remember_selfcheck(False, "register_platform 未接管成功（同名注册被拒）")
        return

    # 3.5) 订阅官方钩子（只读观察型），给页脚喂模型名 / 上下文用量。
    #      注册失败不改变自检结论：卡片照常工作，只是页脚少一两段。
    _apply_metrics_config()
    try:
        HOOKS.clear()
        HOOKS.update(_hooks.register(ctx))
    except Exception as exc:  # pragma: no cover - 防御性
        logger.warning("[larkdeck] 钩子订阅异常: %s", exc, exc_info=True)

    # 3.6) 注册插件命令 `/larkdeck`（公开 API：`ctx.register_command`）。
    #      它把「插件到底在不在动」变成用户自己**问得出来**的一件事 —— 启动自检只证明
    #      「注册那一刻接管成功」，此后插件是死是活没有任何证据，而本项目的失败形态
    #      全是静默的（钩子被改名 ⇒ 页脚空、帧失败 ⇒ 掉成纯文本）。账本见 context。
    #      ⚠️ 命令派发只挂在核心的**空闲态**路径上（`gateway/run_inbound.py` 的 idle 分支），
    #      **飞书网关里**生成回答期间发的命令会被当成普通输入排队 —— 这不是我们的选择，help 里必须写明。
    #      ⚠️ 但**别把它写成绝对规则**（R9 审计低-1）：CLI / TUI 里插件命令是**直接调处理器**的
    #      （`cli.py::_run_plugin_slash_command`、`tui_gateway/methods_tools.py`），没有忙碌概念 ⇒
    #      「仅空闲态可用」在客户端那边**不成立**。原措辞把一条「飞书网关的实现限制」说成了
    #      「这条命令的性质」，用户会在 CLI 里敲之前先怀疑它不能用。
    #      注册不到不是错误：卡片照常工作，只是少一个自检入口（所以不影响自检结论）。
    try:
        register_command = getattr(ctx, "register_command", None)
        if not callable(register_command):
            COMMAND.update({"registered": False,
                            "why": "当前 Hermes 未提供 ctx.register_command()"})
            logger.warning("[larkdeck] 当前 Hermes 未提供 ctx.register_command()，"
                           "`/larkdeck status` 不可用（卡片功能不受影响）")
        else:
            handle_cmd = register_command(
                LARKDECK_COMMAND, _ld_command_card,
                description=_i18n.t("cmd.description"),
                args_hint="[status|config|help]")
            COMMAND.update({"registered": bool(handle_cmd),
                            # ⚠️ 归因必须**可判定**（R9 审计低-6）：真核心的语义是
                            # 「与**内置命令**重名 ⇒ 跳过并返回 None」，而**同名插件命令
                            # 再注册一次是被覆盖、且返回真值**（审计 `inner_reg2.py` 用真
                            # `PluginContext` 实测）。所以旧文案「同名命令已被占用」在核心上
                            # **不可能为真** —— 一句永远不成立的原因会把排障带向错误方向
                            # （用户会去找那个根本不存在的占位者）。
                            "why": "" if handle_cmd else "注册被拒（与内置命令重名，或核心拒绝）"})
            if not handle_cmd:
                logger.warning("[larkdeck] `/larkdeck` 命令注册被拒"
                               "（与内置命令重名，或核心拒绝）")
    except Exception as exc:  # pragma: no cover - 防御性
        COMMAND.update({"registered": False, "why": f"注册异常：{exc}"})
        logger.warning("[larkdeck] `/larkdeck` 命令注册异常: %s", exc, exc_info=True)

    # 4) 启动自检：确认解析出来的 feishu 工厂确实是我们这个。
    try:
        current = platform_registry.get(PLATFORM_NAME)
        ours = current is not None and current.adapter_factory is _factory
    except Exception:
        ours = False
    if ours:
        hooks_ok = [name for name, ok in HOOKS.items() if ok]
        detail = f"Hermes {_compat.hermes_version()} · feishu 平台已由 larkdeck 接管"
        # 传输必须自报：默认值翻了之后，「这个进程到底在跑哪条传输」在真机上**没有别的自证手段**
        # （探针验的是它自己那个进程；卡片长得像不像逐字只有眼睛能判）。这一行让日志能直接回答
        # 「现在生效的是 patch 还是 cardkit」，也让「翻了默认却没重启」当场看得出来。
        detail += f" · native 传输 {LarkDeckMixin._ld_transport()}"
        detail += (f" · 钩子 {'/'.join(hooks_ok)}" if hooks_ok
                   else " · 未订阅到钩子（页脚缺模型/上下文用量）")
        # 命令注册必须**如实自报**：注册不到时要说得出来为什么，否则用户会以为
        # `/larkdeck` 能用、敲了却没反应 —— 又一处静默失灵。
        # ⚠️ 判据是 `COMMAND["registered"]`，而它来自 `ctx.register_command()` 的**返回值**；
        # 但「我们记的」与「核心注册表里真的有没有」是两件事（R9 审计中-6：把它硬编码成 `True`
        # 四门禁全绿）。所以 `check_override.py` 会拿**核心自己的 getter**
        # （`get_plugin_command_handler`）核对这句自报 —— 那句所谓「如实」才有判别力。
        # 注册状态在这里求值一次、也只写一次，避免同一件事两处取值（推论 13）。
        _cmd_registered = bool(COMMAND.get("registered"))
        detail += (f" · /{LARKDECK_COMMAND} 命令已注册" if _cmd_registered
                   else f" · /{LARKDECK_COMMAND} 命令未注册"
                        f"（{COMMAND.get('why') or '未知原因'}）")
        # V085：自证「活着的是哪一份」—— 磁盘对了、内存里是旧代码，是 2026-10-08 真机事故里最难查的
        # 一类（`hermes plugins list` 与磁盘都对不上）。版本现读清单、目录取自本模块清单路径；读不到就
        # 写「读不到」，绝不编。段**追加在行末**：既有断言/解析只认前缀，破坏面最小。
        detail += f" · 插件 {_ld_plugin_self_descriptor()}"
        _remember_selfcheck(True, detail)
    else:
        _remember_selfcheck(False, "注册表里 feishu 仍指向别处，卡片不会生效")
