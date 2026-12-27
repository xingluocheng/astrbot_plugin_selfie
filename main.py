"""astrbot_plugin_selfie —— 大肥鱼自己决定发不发照片。

日常聊天里她自己判断有没有画面感、想不想发一张；要发就自己写提示词，
交给本地 ComfyUI 出图，然后把图发出来。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, StarTools

from . import comfy, judge
from .storage import State

TAG = "[selfie]"
DEFAULT_CHECK_EVERY = 10
DEFAULT_COOLDOWN = 30


class SelfiePlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir: Path = StarTools.get_data_dir("astrbot_plugin_selfie")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.image_dir = self.data_dir / "images"
        self.state = State(self.data_dir)
        self._buffers: dict[str, list[str]] = {}
        self._our_images: dict[str, set[str]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        logger.info(f"{TAG} 已加载，第 {self._cfg('lora_step', 12)} 档 / 权重 {self._cfg('lora_strength', 0.7)}")

    async def initialize(self):
        from .siblings import notice_once

        notice_once(self.context)

    # ------------------------------------------------------------- 配置
    def _raw_text(self, event) -> str:
        """把消息里所有纯文本拼起来；拿不到就退回 message_str。"""
        try:
            parts = []
            for comp in (getattr(getattr(event, "message_obj", None), "message", None) or []):
                if isinstance(comp, Plain):
                    parts.append(str(getattr(comp, "text", "") or ""))
            text = "".join(parts).strip()
            if text:
                return text
        except Exception:
            pass
        return str(getattr(event, "message_str", "") or "").strip()

    def _cfg(self, key: str, default=None):
        value = self.config.get(key, default) if isinstance(self.config, dict) else default
        return default if value is None or value == "" else value

    def _owner_ids(self) -> set[str]:
        raw = str(self._cfg("owner_ids", "") or "")
        return {x.strip() for x in raw.replace("，", ",").split(",") if x.strip()}

    def _is_owner(self, event: AstrMessageEvent) -> bool:
        try:
            sid = str(event.get_sender_id())
        except Exception:
            return False
        return sid in self._owner_ids()

    def _provider(self):
        try:
            return self.context.get_using_provider()
        except Exception as exc:
            logger.debug(f"{TAG} 取模型失败：{exc}")
            return None

    def _lock(self, umo: str) -> asyncio.Lock:
        if umo not in self._locks:
            self._locks[umo] = asyncio.Lock()
        return self._locks[umo]

    # 中文俗称 → danbooru 标准 tag（主人说土话也能出对图）
    SLANG_TAGS = (
        ("假鸡巴", "dildo"), ("假阳具", "dildo"), ("假阴茎", "dildo"),
        ("玩具", "sex toy"), ("肉棒", "dildo"), ("按摩棒", "vibrator"),
        ("小穴", "pussy"), ("阴部", "pussy"),
        ("阴蒂", "clitoris"), ("乳头", "nipples"), ("乳首", "nipples"),
        ("自慰", "masturbation"), ("撸", "masturbation"), ("抠", "fingering"), ("揉", "fingering"), ("手指", "fingers"), ("用手", "hand between own legs"),
        ("插入", "penetration"), ("插进", "penetration in pussy"),
        ("抽插", "sex"), ("做爱", "sex"), ("性交", "sex"),
        ("张开腿", "spread legs"), ("掰开", "spreading"), ("露裆", "crotchless"),
        ("白丝", "white pantyhose"), ("黑丝", "black pantyhose"),
        ("高潮", "orgasm"), ("呻吟", "moaning"), ("潮吹", "squirting"),
    )

    def _normalize_requirement(self, text: str) -> str:
        """把中文俗称换成英文 tag，保留原句一起喂（桥接还会再翻一次）。"""
        out = text or ""
        hits = []
        for cn, tag in self.SLANG_TAGS:
            if cn in out:
                hits.append(tag)
        if hits:
            # 去掉重复，拼在后面
            uniq = []
            for t in hits:
                if t not in uniq:
                    uniq.append(t)
            out = f"{out}, {', '.join(uniq)}"
        return out

    # ------------------------------------------------------------- 基于上一张改
    SAME_KEYS = ("一样", "同款", "上一张", "上张", "上次那样", "照之前", "类似",
                 "差不多", "这张", "还是刚才", "再来一张", "改一下", "调整",
                 "换个姿势", "换成", "改成")

    def _wants_edit_of_last(self, requirement: str) -> bool:
        if not requirement:
            return False
        return any(k in requirement for k in self.SAME_KEYS)

    @staticmethod
    def _similar(a: str, b: str) -> float:
        """粗略相似度：按字符二元组算 Jaccard。"""
        if not a or not b:
            return 0.0
        ga = {a[i:i + 2] for i in range(len(a) - 1)}
        gb = {b[i:i + 2] for i in range(len(b) - 1)}
        if not ga or not gb:
            return 0.0
        return len(ga & gb) / len(ga | gb)

    BIG_CHANGE_KEYS = ("转过身", "转过来", "转过去", "背对", "跪", "站起来", "站起",
                       "趴", "躺下", "侧躺", "张开腿", "分开腿", "抬起", "弯腰",
                       "高潮", "换姿势", "换个姿势", "翻身", "坐起", "蹲")

    def _big_change(self, text: str) -> bool:
        return any(k in (text or "") for k in self.BIG_CHANGE_KEYS)

    # ------------------------------------------------------------- 丝袜颜色
    BLACK_HOSE = ("黑丝", "黑色丝袜", "黑丝袜", "black pantyhose", "black tights")
    WHITE_HOSE = ("白丝", "白色丝袜", "白丝袜", "white pantyhose", "white tights")

    def _apply_hose_color(self, requirement: str, prompt: str) -> tuple[str, str]:
        """主人点名黑丝/白丝就锁死颜色，另一边进负面。"""
        low = (requirement or "").lower()
        if any(k in low for k in self.BLACK_HOSE):
            if "black pantyhose" not in prompt.lower():
                prompt = f"{prompt}, black pantyhose, black tights"
            logger.info(f"{TAG} 主人要黑丝 → 锁黑丝")
            return prompt, "white pantyhose, white tights, white stockings"
        if any(k in low for k in self.WHITE_HOSE):
            if "white pantyhose" not in prompt.lower():
                prompt = f"{prompt}, white pantyhose, white tights"
            logger.info(f"{TAG} 主人要白丝 → 锁白丝")
            return prompt, "black pantyhose, black tights, black stockings"
        return prompt, ""

    # ------------------------------------------------------------- 场景提取
    SCENE_MAP = (
        (("睡觉", "睡了", "晚安", "困", "睡觉了", "躺下"), 
         "sleeping in bed, under blanket, pajamas, sleepy eyes, dim lamp light, night"),
        (("起床", "早上好", "早安", "刚醒"), 
         "just woke up, messy hair, morning sunlight through window, sitting on bed"),
        (("下雨", "雨天", "淋雨", "雷"), 
         "rain outside window, overcast light, watching the rain"),
        (("吃饭", "饿了", "吃夜宵", "吃早饭", "吃午饭", "吃晚饭"), 
         "eating at table, food on plate, holding chopsticks"),
        (("洗澡", "泡澡", "淋浴"), 
         "bathroom, wet hair, towel around body, steam"),
        (("出门", "上班", "上学", "上课", "去公司"), 
         "outdoors, walking on street, carrying bag, daylight"),
        (("海边", "沙滩", "游泳"), 
         "beach, sea waves, bright sun, summer"),
        (("看番", "追剧", "看视频", "刷手机"), 
         "sitting on sofa, watching screen, relaxed"),
    )

    def _scene_hint(self, umo: str) -> str:
        """从最近的聊天里认出她此刻在哪、在干嘛。"""
        lines = self._buffers.get(umo, [])[-10:]
        text = " ".join(lines)
        for keys, tags in self.SCENE_MAP:
            if any(k in text for k in keys):
                logger.info(f"{TAG} 场景命中：{keys[0]} → {tags[:40]}")
                return tags
        return ""

    # ------------------------------------------------------------- 自拍构图
    SELFIE_KEYS = ("自拍", "自拍照", "拍一张", "拍张照", "selfie", "合照")
    SELFIE_TAGS = ("selfie, holding smartphone, arm extended toward viewer, "
                   "phone visible in frame, from front, close-up on upper body, looking at viewer")

    @classmethod
    def _is_selfie_request(cls, text: str) -> bool:
        low = (text or "").lower()
        if any(cls._is_negated(low, k) for k in cls.SELFIE_KEYS):
            return False
        return any(k in low for k in cls.SELFIE_KEYS)

    # ------------------------------------------------------------- 否定识别
    NEG_WORDS = ("不要", "别", "不用", "不许", "禁止", "不准", "勿", "没有")
    NEG_WORDS_EN = ("no", "not", "without", "dont", "don't")

    @classmethod
    def _head_negated(cls, low: str, pos: int) -> bool:
        head = low[max(0, pos - 8):pos]
        if any(w in head for w in cls.NEG_WORDS):
            return True
        return any(
            re.search(r"(?<![a-z])" + w + r"(?![a-z])", head)
            for w in cls.NEG_WORDS_EN
        )

    @classmethod
    def _is_negated(cls, text: str, keyword: str) -> bool:
        """判断 text 里的 keyword 前面是不是跟着否定词。"""
        low = (text or "").lower()
        kw = keyword.lower()
        if kw.isascii():
            m = re.search(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", low)
            if not m:
                return False
            return cls._head_negated(low, m.start())
        idx = low.find(kw)
        if idx < 0:
            return False
        return cls._head_negated(low, idx)

    # ------------------------------------------------------------- 底模路由
    # 只有「玩具 / 插入」才换底模；用手自慰继续走 Illustrious
    INSERT_KEYS = ("假鸡巴", "假阳具", "肉棒", "按摩棒", "跳蛋", "插入", "插进",
                   "抽插", "dildo", "penetration", "insert")
    FINGER_KEYS = ("自慰", "用手", "手指", "抠", "揉", "masturbat", "fingering")

    # 「加一个男人」类请求：SDXL 默认只画一个妹子，必须补双人 tag，
    # 否则男人会被吞掉、只剩她一个人在镜头里。
    MAN_KEYS = ("男人", "男生", "男的", "男性", "男友", "男朋友", "老公", "双人",
                "两个人", "两人", "小哥哥", "男伴", "男优", "1boy", "1man",
                "man", "men", "male", "guy", "boy", "boyfriend", "husband",
                "partner", "two people", "two guys")
    MAN_TAGS = ("1boy, 1girl, two people, penis, erect penis, penetration, "
                "penis in pussy, vaginal, male body visible")
    MAN_NEG = ("solo, 1girl only, no male, no penis, censored, mosaic, "
               "multiple views, panel split, comic, text")
    POV_KEYS = ("第一视角", "第一人称", "男人视角", "男视角", "pov", "male pov")
    POV_TAGS = "pov, male pov, from below, looking down"

    # 「后入」类请求：补背面被进入的 tag，免得只画妹子背影或侧面抱在一起
    BEHIND_KEYS = ("后入", "后入式", "从后面", "从背后", "背后", "后面进", "后面插",
                   "跪趴", "狗爬", "doggy", "doggy style", "from behind",
                   "behind her", "rear entry")
    BEHIND_TAGS = ("from behind, doggy style, on all fours, bent over, ass up, "
                   "back view, looking back, man behind her, penis in pussy from behind, "
                   "rear penetration, hips gripped, pantyhose pulled down around thighs")
    BEHIND_NEG = ("solo, no male, no penis, face to face, sitting, standing, "
                  "censored, mosaic, panel split, comic")

    def _needs_insert_model(self, text: str) -> bool:
        low = (text or "").lower()
        return any(k in low for k in self.INSERT_KEYS)

    @staticmethod
    def _hit_key(low: str, key: str) -> bool:
        """英文键按词边界匹配：woman / female / behind 不会误中 man / male。"""
        if not key.isascii():
            return key in low
        pat = r"(?<![a-z0-9])" + re.escape(key) + r"(?![a-z0-9])"
        return re.search(pat, low) is not None

    def _hit_keys(self, text: str, keys) -> bool:
        low = (text or "").lower()
        for k in keys:
            if not self._hit_key(low, k):
                continue
            if self._is_negated(low, k):
                continue
            return True
        return False

    def _wants_man(self, text: str) -> bool:
        return self._hit_keys(text, self.MAN_KEYS)

    def _wants_behind(self, text: str) -> bool:
        return self._hit_keys(text, self.BEHIND_KEYS)

    def _man_prompt(self, prompt: str, requirement: str) -> str:
        """补双人 tag，第一视角再加 pov tag，后入再加后入 tag。"""
        add = self.MAN_TAGS
        if self._hit_keys(requirement, self.POV_KEYS):
            add = f"{self.POV_TAGS}, {add}"
        if self._wants_behind(requirement):
            add = f"{self.BEHIND_TAGS}, {add}"
        if "1boy" not in prompt.lower():
            prompt = f"{prompt}, {add}"
        return prompt

    # 换一次底模要 80~160 秒（6.6GB 权重卸载再加载），来回切太亏：
    # 刚切到插入底模后的一段时间里，普通请求也继续用它，TTL 到了再回默认。
    def _sticky_ckpt(self, ckpt: str) -> str:
        try:
            ttl = float(self._cfg("ckpt_sticky_minutes", 30) or 0)
        except Exception:
            ttl = 30.0
        if ckpt:
            return ckpt
        if ttl <= 0:
            return ""
        cur = self.state.data.get("active_ckpt") or {}
        name = str(cur.get("name") or "")
        at = float(cur.get("at") or 0)
        if name and (time.time() - at) < ttl * 60:
            logger.info(f"{TAG} 底模还热着（{name}），这次不切回默认")
            return name
        return ""

    def _remember_ckpt(self, ckpt: str) -> None:
        self.state.data["active_ckpt"] = {
            "name": ckpt or "",
            "at": time.time(),
        }
        self.state.save()

    # ------------------------------------------------------------- 参考图保护
    FRAMING_WORDS = ("close-up on crotch", "closeup", "close-up", "cowboy shot",
                     "full body", "upper body", "from below", "from above",
                     "wide shot", "portrait", "face focus")

    @classmethod
    def _strip_framing(cls, prompt: str) -> str:
        """用参考图时必须让参考图的构图说话，提示词里的景别词要删掉。"""
        out = prompt
        for w in cls.FRAMING_WORDS:
            out = out.replace(w, "")
        return ", ".join(x.strip() for x in out.split(",") if x.strip())

    # ------------------------------------------------------------- 参考图库
    def _pick_reference(self, requirement: str):
        """从 refs 目录里挑一张跟要求最贴的参考图。"""
        ref_dir = self.data_dir / "refs"
        if not ref_dir.exists():
            return None
        meta_path = ref_dir / "refs.json"
        meta = {}
        try:
            if meta_path.exists():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}

        best, best_score = None, 0
        low = (requirement or "").lower()
        for name, info in meta.items():
            score = sum(1 for t in info.get("tags", []) if t.lower() in low)
            if score > best_score and (ref_dir / name).exists():
                best, best_score = ref_dir / name, score
        if best:
            logger.info(f"{TAG} 用参考图：{best.name}（命中 {best_score} 个词）")
            return best

        # 没命中就轮着用，保证每次都有参考
        pool = sorted(p for p in ref_dir.glob("*.jpg")) + sorted(p for p in ref_dir.glob("*.png"))
        if pool:
            idx = int(self.state.data.get("ref_idx", 0)) % len(pool)
            self.state.data["ref_idx"] = idx + 1
            self.state.save()
            logger.info(f"{TAG} 用参考图（轮换）：{pool[idx].name}")
            return pool[idx]
        return None

    # ------------------------------------------------------------- 成人向
    # 判断成人向的关键词：只用歧义小的词（「插」「舔」「逼」这类单字会误判，已剔除）
    NSFW_KEYS = ("裸", "没穿", "全裸", "自慰", "阴蒂", "小穴", "做爱", "性交",
                 "乳头", "内射", "口交", "呻吟", "高潮", "假阳具", "假鸡巴",
                 "插入", "插进", "插入体内",
                 "nude", "naked", "pussy", "masturbat", "creampie",
                 "dildo", "uncensored")

    def _is_nsfw_request(self, text: str) -> bool:
        low = (text or "").lower()
        return any(k in low for k in self.NSFW_KEYS)

    def _nsfw_on(self) -> bool:
        return bool(self._cfg("nsfw_enabled", False))

    # ------------------------------------------------------------- 观察

    # ------------------------------------------------------------- 聊天图片
    async def _save_chat_images(self, event, umo: str) -> list[Path]:
        """把这条消息里的图片存下来，返回本地路径。"""
        saved: list[Path] = []
        try:
            chain = getattr(getattr(event, "message_obj", None), "message", None) or []
        except Exception:
            chain = []
        chat_dir = self.data_dir / "chat_images"
        chat_dir.mkdir(parents=True, exist_ok=True)
        for comp in chain:
            if not isinstance(comp, Image):
                continue
            try:
                path = await comp.convert_to_file_path()
                if not path:
                    continue
                src = Path(path)
                if not src.exists():
                    continue
                stamp = int(time.time() * 1000)
                dst = chat_dir / f"chat-{stamp}.png"
                dst.write_bytes(src.read_bytes())
                saved.append(dst)
            except Exception as exc:
                logger.debug(f"{TAG} 聊天图片落盘失败：{exc}")
        if saved:
            self.state.data[f"chat_image:{umo}"] = {
                "path": str(saved[-1]),
                "ts": time.time(),
            }
            logger.info(f"{TAG} 收到聊天图片：{saved[-1].name}")
        return saved

    # ------------------------------------------------------------- 鱼片
    @filter.event_message_type(EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        if not bool(self._cfg("enabled", True)):
            return
        text = (event.message_str or "").strip()
        if not text or text.startswith("/"):
            return
        try:
            if str(event.get_sender_id()) == str(event.get_self_id()):
                return
        except Exception:
            pass

        umo = getattr(event, "unified_msg_origin", "") or ""
        if not umo:
            return

        # 聊天里发的图：先落盘，判断时可以参考
        imgs: list[Path] = []
        try:
            imgs = await self._save_chat_images(event, umo)
        except Exception as exc:
            logger.debug(f"{TAG} 读聊天图片出错：{exc}")

        # 缓冲里带上说话人，判断时才知道谁说了什么
        # 注意：这里必须在「自动判断开关」之前执行——关掉自动模式也要记聊天，
        # 否则 /自拍 看不到上下文，只能按训练集的老样子出图。
        try:
            speaker = "主人" if self._is_owner(event) else (event.get_sender_name() or "群友")
        except Exception:
            speaker = "群友"
        buf = self._buffers.setdefault(umo, [])
        if imgs:
            buf.append(f"{speaker}: [发了{len(imgs)}张图] {text[:180]}")
        else:
            buf.append(f"{speaker}: {text[:200]}")
        del buf[:-30]

        # 只用指令模式：平时聊天不自动拍图（也就不动表情包）
        if not bool(self._cfg("auto_enabled", False)):
            return

        count = self.state.bump(umo)
        every = int(self._cfg("selfie_check_every", DEFAULT_CHECK_EVERY) or DEFAULT_CHECK_EVERY)

        owner_direct = self._is_owner(event) and self._looks_like_request(text)
        if not owner_direct and count < every:
            return
        self.state.reset_counter(umo)

        # 群聊没开就只在私聊里发
        if not bool(self._cfg("group_enabled", False)) and not event.is_private_chat():
            return
        cooldown = int(self._cfg("cooldown_minutes", DEFAULT_COOLDOWN) or 0)
        if not owner_direct and self.state.in_cooldown(cooldown):
            return

        verdict = await self._judge(event, umo, owner_direct)
        if not verdict or not verdict.get("send"):
            return
        if not owner_direct and random.random() > float(self._cfg("send_probability", 0.8) or 0.8):
            logger.debug(f"{TAG} 判定成立但随机跳过")
            return

        if self.state.has_flag(umo, "busy", ttl=240):
            logger.debug(f"{TAG} 正在拍图，跳过本轮自动出图")
            return

        async with self._lock(umo):
            if not owner_direct and self.state.in_cooldown(cooldown):
                return
            self.state.set_flag(umo, "busy")
            try:
                path = await self.make_image(verdict["prompt"], tag="chat")
            except comfy.ComfyError as exc:
                logger.warning(f"{TAG} 出图失败：{exc}")
                return
            finally:
                self.state.clear_flag(umo, "busy")
            self.state.mark(doing=verdict.get("doing", ""), path=str(path))
            self.state.set_flag(umo, "sent")
            self._our_images.setdefault(umo, set()).add(str(path.name))
            logger.info(f"{TAG} 发图：{verdict.get('doing','')}")

        doing = verdict.get("doing") or "刚拍了张照"
        self._tell_diary(event, umo, doing)
        yield event.chain_result([Plain(doing), Image.fromFileSystem(str(path))])

        if bool(self._cfg("notify_owner", False)):
            await self._notify_owner(event, path, doing)

    # ------------------------------------------------------------- 日记联动
    def _tell_diary(self, event: AstrMessageEvent, umo: str, doing: str) -> None:
        """把「她拍了什么」告诉日记插件，让日记里能写上这件事。"""
        try:
            star = self.context.get_registered_star("astrbot_plugin_diary")
        except Exception:
            return
        if star is None:
            return
        plugin = getattr(star, "star_cls", None) or star
        fn = getattr(plugin, "record_selfie", None)
        if fn is None:
            return
        try:
            uid = str(event.get_sender_id() or "")
            fn(umo, uid, doing)
        except Exception as exc:
            logger.debug(f"{TAG} 通知日记失败：{exc}")
    # ------------------------------------------------------------- 判断
    async def _judge(self, event: AstrMessageEvent, umo: str, owner_direct: bool,
                     requirement: str = "") -> dict | None:
        last_path_hint = str(self.state.data.get("last_path", "") or "")
        last_req_hint = str(self.state.data.get("last_req", "") or "")
        is_edit = False
        if last_path_hint and Path(last_path_hint).exists():
            if self._wants_edit_of_last(requirement) or (
                last_req_hint and self._similar(requirement, last_req_hint) >= 0.5
            ):
                is_edit = True
        limit = int(self._cfg("context_lines", 16) or 16)
        lines = self._buffers.get(umo, [])[-limit:]
        context_lines = "\n".join(f"- {x}" for x in lines) or "（暂时没什么聊天内容）"

        # 上次拍过什么，让她别重复构图
        last = str(self.state.data.get("last_doing", "") or "").strip()
        if last:
            context_lines += f"\n- （上次自己拍的是：{last}，这次换个场景或姿势）"

        trigger = "主人直接要照片" if owner_direct else ""
        logger.info(f"{TAG} 判断：上下文 {len(lines)} 条，要求「{requirement[:40]}」")
        verdict = await judge.ask_should_send(
            self._provider(), context_lines, trigger, requirement,
            allow_nsfw=self._nsfw_on(), edit_hint=is_edit,
        )
        if verdict.get("send"):
            logger.info(f"{TAG} 判定发图：{verdict.get('doing','')} | {verdict['prompt'][:60]}")
        return verdict

    @staticmethod
    def _looks_like_request(text: str) -> bool:
        words = ("照片", "自拍", "发张", "发个图", "给我看", "看看你", "画一张", "生成", "来一张")
        return any(w in text for w in words)

    # ------------------------------------------------------------- 出图
    async def make_image(self, prompt: str, tag: str = "selfie",
                         strength: float = 0.0, ref_path: "Path | None" = None,
                         denoise: float = 0.0, ckpt: str = "",
                         neg_extra: str = "") -> Path:
        """生成一张图，返回本地路径。qzone 插件也调这个。

        strength > 0 时覆盖配置里的 LoRA 权重（换服装时压低，减轻训练集惯性）。
        """
        low = prompt.lower()
        if self._nsfw_on() and any(k in low for k in ("nude", "naked", "pussy", "masturbat", "裸", "没穿", "自慰", "阴蒂")):
            anatomy = str(self._cfg("anatomy_tags", "") or "").strip()
            if anatomy:
                prompt = f"{prompt}, {anatomy}, whale tail behind body"

            # 玩具标签只在主人确实要玩具时才加
            toy_words = ("假鸡巴", "假阳具", "玩具", "肉棒", "按摩棒", "跳蛋",
                         "插入", "插进", "dildo", "vibrator", "sex toy", "penetration")
            if any(w in low for w in toy_words) and "1boy" not in low:
                toy = str(self._cfg("toy_tags", "") or "").strip()
                if toy:
                    prompt = f"{prompt}, {toy}"
                    logger.info(f"{TAG} 主人要玩具，追加 toy_tags")
        face = str(self._cfg("face_hint", "") or "").strip()
        if face and face.split(",")[0].strip().lower() not in prompt.lower():
            prompt = f"{prompt}, {face}"
        hint = str(self._cfg("style_hint", "") or "").strip()
        if hint:
            prompt = f"{prompt}, {hint}"
        detail = str(self._cfg("detail_tags", "") or "").strip()
        if detail:
            prompt = f"{prompt}, {detail}"
        extra = str(self._cfg("extra_tags", "") or "").strip()
        if extra:
            prompt = f"{prompt}, {extra}"
        _ref_b64 = ""
        if ref_path:
            try:
                import base64 as _b64
                # 参考图的构图优先：删掉提示词里的景别词，denoise 压到 0.45 以内
                prompt = self._strip_framing(prompt)
                denoise = min(float(denoise or 0.45), 0.45)
                _ref_b64 = _b64.b64encode(Path(ref_path).read_bytes()).decode("ascii")
                logger.info(f"{TAG} 用参考图：{Path(ref_path).name} denoise={denoise:.2f}（已去景别词）")
            except Exception as exc:
                logger.warning(f"{TAG} 读参考图失败，改回文生图：{exc}")
                _ref_b64 = ""

        ckpt = self._sticky_ckpt(ckpt)
        _t0 = time.time()
        raw = await asyncio.to_thread(
            comfy.generate,
            str(self._cfg("bridge_url", "http://127.0.0.1:8190")),
            prompt,
            str(self._cfg("size", "832x1152")),
            int(self._cfg("steps", 28)),
            float(self._cfg("cfg", 5.5)),
            str(self._cfg("model_name", "dafeiyu")),
            float(strength),
            _ref_b64,
            float(denoise or 0.45),
            ckpt,
            neg_extra,
        )
        self._remember_ckpt(ckpt)
        logger.info(f"{TAG} 出图完成 {time.time() - _t0:.1f}s（底模 {ckpt or '默认'}）")
        path = comfy.save(raw, self.image_dir, tag=tag)

        # 成人向的另外存一份到桌面「鱼片」，方便主人自己翻
        if self._nsfw_on() and self._is_nsfw_request(prompt):
            try:
                raw_dir = str(self._cfg("nsfw_dir", "") or "").strip()
                out_dir = None
                if raw_dir:
                    out_dir = Path(raw_dir).expanduser()
                elif self._fish_on_desktop():
                    out_dir = self._desktop_dir() / "鱼片"
                if out_dir is not None:
                    out_dir.mkdir(parents=True, exist_ok=True)
                    import shutil as _sh
                    _sh.copy2(path, out_dir / path.name)
                    logger.info(f"{TAG} 成人向已存鱼片：{path.name}")
            except Exception as exc:
                logger.debug(f"{TAG} 存鱼片失败：{exc}")
        keep = int(self._cfg("max_keep_images", 200) or 0)
        removed = comfy.prune(self.image_dir, keep)
        if removed:
            logger.debug(f"{TAG} 清理旧图 {removed} 张")
        return path

    async def make_post_image(self, intent: str) -> Path | None:
        """给空间说说配一张图。intent 是想表达的画面。"""
        if not bool(self._cfg("qzone_attach", True)):
            return None
        prompt = (
            "dafeiyu, 1girl, solo, cute, youthful, petite, big eyes, "
            f"{intent}, masterpiece, best quality, very aesthetic, absurdres"
        )
        try:
            return await self.make_image(prompt, tag="qzone")
        except comfy.ComfyError as exc:
            logger.warning(f"{TAG} 空间配图失败：{exc}")
            return None

    # ------------------------------------------------------------- 表情包抑制
    @filter.on_decorating_result(priority=60)
    async def strip_sticker(self, event: AstrMessageEvent):
        if not bool(self._cfg("suppress_sticker", True)):
            return
        if not bool(self._cfg("auto_enabled", False)):
            return
        umo = getattr(event, "unified_msg_origin", "") or ""
        if not umo or not self.state.has_flag(umo, "sent", ttl=90):
            return
        result = event.get_result()
        if not result or not getattr(result, "chain", None):
            return
        ours = self._our_images.get(umo, set())
        kept = []
        dropped = 0
        for comp in result.chain:
            if isinstance(comp, Image):
                name = ""
                try:
                    name = Path(str(getattr(comp, "file", "") or getattr(comp, "url", ""))).name
                except Exception:
                    name = ""
                if name in ours or not name:
                    kept.append(comp)
                    continue
                dropped += 1
                continue
            kept.append(comp)
        if dropped:
            result.chain = kept
            logger.debug(f"{TAG} 去掉了 {dropped} 个表情包")

    # ------------------------------------------------------------- 工具
    @filter.llm_tool(name="selfie_post_image")
    async def tool_post_image(self, event: AstrMessageEvent, intent: str) -> str:
        """发空间说说时，需要配一张自己的照片就用这个。

        Args:
            intent(string): 这张图想表达的画面，比如「在窗边吃早饭，晨光」「睡前抱膝坐着，台灯」
        """
        path = await self.make_post_image(intent)
        if not path:
            return "配图失败，这次说说只发文字。"
        return f"配图已生成：{path}"

    # ------------------------------------------------------------- 鱼片箱
    @staticmethod
    def _desktop_dir() -> Path:
        """真实桌面目录（可能是 OneDrive 重定向）。"""
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                raw, _ = winreg.QueryValueEx(key, "Desktop")
            p = Path(os.path.expandvars(str(raw)))
            if p.is_dir():
                return p
        except Exception:
            pass
        for p in (Path.home() / "Desktop", Path.home() / "OneDrive" / "Desktop", Path.home() / "桌面"):
            if p.is_dir():
                return p
        return Path.home()

    def _fish_on_desktop(self) -> bool:
        return bool(self._cfg("fish_desktop", True))

    def _fish_dir(self) -> Path:
        raw = str(self._cfg("nsfw_dir", "") or "").strip()
        if raw:
            return Path(raw).expanduser()
        if self._fish_on_desktop():
            return self._desktop_dir() / "鱼片"
        return self.data_dir / "鱼片"

    def _fish_files(self, keyword: str = "") -> list[Path]:
        root = self._fish_dir()
        if not root.is_dir():
            return []
        exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
        files = [p for p in root.iterdir() if p.is_file() and p.suffix.lower() in exts]
        kw = (keyword or "").strip().lower()
        if kw:
            hit = [p for p in files if kw in p.name.lower()]
            if hit:
                files = hit
        return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)

    def _fish_pick(self, count: int = 1, keyword: str = "", newest: bool = False) -> list[Path]:
        files = self._fish_files(keyword)
        if not files:
            return []
        count = max(1, min(int(count or 1), 9))
        if newest:
            return files[:count]
        pool = files[:200]
        return random.sample(pool, min(count, len(pool)))

    async def _fish_send(self, event: AstrMessageEvent, paths: list[Path]) -> None:
        umo = getattr(event, "unified_msg_origin", "") or ""
        self._our_images.setdefault(umo, set()).update(p.name for p in paths)

    @filter.command("鱼片")
    async def cmd_fish(self, event: AstrMessageEvent):
        """从鱼片文件夹里挑图发出来：/鱼片 /鱼片 3 /鱼片 连裤袜"""
        raw = self._raw_text(event).replace("/鱼片", "").replace("鱼片", "").strip()
        count, keyword = 1, raw
        if raw and raw.split()[0].isdigit():
            count = int(raw.split()[0])
            keyword = raw[len(raw.split()[0]):].strip()
        paths = self._fish_pick(count=count, keyword=keyword, newest=bool(count > 1))
        if not paths:
            yield event.plain_result("鱼片里没翻到，可能名字不对。")
            return
        await self._fish_send(event, paths)
        for p in paths:
            yield event.image_result(str(p))

    @filter.llm_tool(name="selfie_send_fish_pic")
    async def tool_send_fish(self, event: AstrMessageEvent, count: int = 3,
                             keyword: str = "", newest: bool = True) -> str:
        """把以前拍的成人照片发给主人。

        主人提到鱼片、图库、以前的照片、「上次那张」，或者让你打开桌面上的鱼片文件夹、
        从里面挑图发过来，都用这个。张数自己按语境定：他说「几张」就给三张左右，
        说「一张」就给一张，没说就三张。别说自己看不到文件夹、也别说让他自己去翻。

        Args:
            count(number): 发几张，1-9，默认 3
            keyword(string): 想按文件名里的字筛，比如「连裤袜」「自慰」，留空就挑最新的
            newest(boolean): 是否优先最新的，默认 true
        """
        paths = self._fish_pick(count=count, keyword=keyword, newest=newest)
        if not paths:
            return "鱼片里没有符合条件的图，换个说法或者不加关键词再试。"
        await self._fish_send(event, paths)
        umo = getattr(event, "unified_msg_origin", "") or ""
        chain = [Image.fromFileSystem(str(p)) for p in paths]
        try:
            from astrbot.api.event import MessageChain
            await self.context.send_message(umo, MessageChain(chain))
            return f"已发出 {len(paths)} 张鱼片：{', '.join(p.name for p in paths)}"
        except Exception as exc:
            logger.warning(f"{TAG} 发鱼片失败：{exc}")
            return f"图找到了但没发出去：{type(exc).__name__} {exc}"

    # ------------------------------------------------------------- 指令
    @filter.command("自拍")
    async def cmd_selfie(self, event: AstrMessageEvent):
        """让她现在拍一张。"""
        if not bool(self._cfg("enabled", True)):
            yield event.plain_result("自拍功能关着。")
            return
        umo = getattr(event, "unified_msg_origin", "") or ""
        raw = self._raw_text(event)
        requirement = raw.replace("/自拍", "").replace("自拍", "").strip()
        if requirement and self._is_nsfw_request(requirement) and not self._nsfw_on():
            yield event.plain_result(str(self._cfg("nsfw_reject_text", "这个不拍啦，说点别的嘛")))
            return
        if not requirement:
            requirement = (
                "先读上面的聊天判断她此刻在干什么（睡觉？吃饭？出门？），"
                "把场景、时间、衣着、动作都写进画面；聊天里提到的地点或衣服必须出现"
            )
        verdict = await self._judge(event, umo, owner_direct=True, requirement=requirement)
        prompt = (verdict or {}).get("prompt") or ""
        if requirement:
            requirement = self._normalize_requirement(requirement)
        if not prompt and requirement:
            # 模型没给提示词（内容让她写到一半卡住时会发生）→ 直接用主人的原话兜底
            extra = str(self._cfg("anatomy_tags", "") or "").strip()
            # 把最近的聊天也拼进来，让画面接着上文
            limit = int(self._cfg("context_lines", 16) or 16)
            recent = self._buffers.get(umo, [])[-4:]
            ctx = " ".join(x.split(": ", 1)[-1] for x in recent)
            prompt = (
                "dafeiyu, 1girl, solo, deep blue hair, cyan gradient hair, fin ears, "
                "whale tail behind body, soft youthful face, detailed sparkling eyes, "
                f"{requirement}, {extra}".strip(", ")
            )
            if ctx:
                prompt = f"{prompt}, {ctx}"
            logger.info(f"{TAG} 用原话兜底出图：{requirement[:50]}")
        if not prompt:
            yield event.plain_result("这会儿没想好拍什么…")
            return
        if self.state.has_flag(umo, "busy", ttl=240):
            yield event.plain_result("正在拍呢，等这张出来。")
            return

        yield event.plain_result("等我一下，拍一张。")
        async with self._lock(umo):
            if self.state.has_flag(umo, "busy", ttl=240):
                yield event.plain_result("正在拍呢，等这张出来。")
                return
            self.state.set_flag(umo, "busy")
            try:
                outfit_words = ("穿", "服", "裙", "衣", "装")
                strength = 0.65 if any(w in requirement for w in outfit_words) else 0.0

                # 说得跟上一张差不多 / 明确说"和上一张一样" → 在上一张基础上改
                last_path = str(self.state.data.get("last_path", "") or "")
                last_req = str(self.state.data.get("last_req", "") or "")
                ref_path = None
                denoise = 0.0
                if last_path and Path(last_path).exists():
                    sim = self._similar(requirement, last_req)
                    if self._wants_edit_of_last(requirement) or (last_req and sim >= 0.5):
                        ref_path = Path(last_path)
                        # 幅度交给她自己判断；姿势类要求强制抬高，免得"改完跟原图一样"
                        try:
                            dval = float((verdict or {}).get("denoise") or 0)
                        except Exception:
                            dval = 0.0
                        denoise = dval if dval else float(self._cfg("edit_denoise", 0.45) or 0.45)
                        if self._big_change(requirement):
                            denoise = max(denoise, 0.58)
                            logger.info(f"{TAG} 姿势类改动，denoise 抬到 {denoise:.2f}")
                        denoise = min(0.68, max(0.28, denoise))
                        logger.info(f"{TAG} 判定为在上一张上改（相似度 {sim:.2f}）")

                # 成人向且开了「先用参考图」→ 用参考图库里的构图
                # 只有明确要玩具/插入时才用参考图库；普通的潮吹、自慰不用
                if ref_path is None and self._nsfw_on() and self._cfg("ref_use", False) \
                        and self._needs_insert_model(requirement) \
                        and not self._wants_man(requirement) \
                        and not self._wants_behind(requirement):
                    ref_path = self._pick_reference(requirement)
                    denoise = float(self._cfg("ref_denoise", 0.55) or 0.55)

                # 从聊天里认出当前场景；但主人明确点了动作时，场景不许覆盖动作
                action_keys = self.FINGER_KEYS + self.INSERT_KEYS + (
                    "高潮", "潮吹", "裸", "没穿", "全裸", "脱", "露", "做爱", "口交",
                )
                has_action = any(k in (requirement or "").lower() for k in action_keys) \
                    or self._wants_man(requirement) or self._wants_behind(requirement)
                if not has_action:
                    scene = self._scene_hint(umo)
                    if scene and scene.split(",")[0].strip().lower() not in prompt.lower():
                        prompt = f"{prompt}, {scene}"
                else:
                    logger.info(f"{TAG} 主人点了具体动作，跳过场景覆盖")
                    # 动作场景不要「举着手机自拍」那种构图
                    for w in ("selfie", "holding smartphone", "arm extended",
                              "phone visible in frame", "taking selfie"):
                        if w in prompt.lower():
                            prompt = prompt.lower().replace(w, "")
                    prompt = ", ".join(x.strip() for x in prompt.split(",") if x.strip())
                    logger.info(f"{TAG} 已去掉自拍构图词")

                # 丝袜颜色：主人说了哪个就锁哪个（neg_extra 必须先初始化）
                neg_extra = ""
                prompt, hose_neg = self._apply_hose_color(requirement, prompt)
                if hose_neg:
                    neg_extra = (neg_extra + ", " + hose_neg).strip(", ")

                # 插入类 → 换 hassaku；日常 → 用 Illustrious
                ckpt = ""
                low_req = (requirement or "").lower()
                finger_negated = any(
                    self._is_negated(low_req, k) for k in self.FINGER_KEYS
                )
                if finger_negated:
                    logger.info(f"{TAG} 主人说不要自慰 → 手放好，不加手指 tag")
                    prompt = f"{prompt}, hands on lap, arms at sides"
                    neg_extra = "hand between legs, fingering, masturbation, pussy juice"
                elif self._wants_man(requirement) or self._wants_behind(requirement):
                    # 加一个男人 / 后入：强制双人 tag + hassaku 底模 + 禁参考图
                    ckpt = str(self._cfg("insert_checkpoint", "") or "")
                    prompt = self._man_prompt(prompt, requirement)
                    neg_extra = (neg_extra + ", " + self.MAN_NEG).strip(", ")
                    if self._wants_behind(requirement):
                        neg_extra = (neg_extra + ", " + self.BEHIND_NEG).strip(", ")
                        logger.info(f"{TAG} 后入，补背面 tag，底模 {ckpt or '默认'}")
                    else:
                        logger.info(f"{TAG} 要加男人，补双人 tag，底模 {ckpt or '默认'}")
                    ref_path = None
                    denoise = 0.0
                elif any(k in low_req for k in self.FINGER_KEYS):
                    finger = "hand between own legs, fingering, fingers inside pussy, masturbation"
                    if "fingering" not in prompt.lower():
                        prompt = f"{prompt}, {finger}"
                    logger.info(f"{TAG} 用手自慰，保持 Illustrious，补手指 tag")
                elif self._needs_insert_model(requirement) or self._needs_insert_model(prompt):
                    ckpt = str(self._cfg("insert_checkpoint", "") or "")
                    if ckpt:
                        logger.info(f"{TAG} 插入类内容，底模切到 {ckpt}")
                path = await self.make_image(prompt, tag="cmd", strength=strength,
                                             ref_path=ref_path, denoise=denoise, ckpt=ckpt,
                                             neg_extra=neg_extra)
            except comfy.ComfyError as exc:
                yield event.plain_result(f"拍失败了：{exc}")
                return
            except Exception as exc:
                logger.warning(f"{TAG} 出图异常：{exc}")
                yield event.plain_result(f"拍失败了：{type(exc).__name__} {exc}")
                return
            finally:
                self.state.clear_flag(umo, "busy")
        self.state.mark(doing="主人在要照片", path=str(path))
        self.state.data["last_req"] = requirement
        self.state.save()
        self.state.set_flag(umo, "sent")
        self._our_images.setdefault(umo, set()).add(str(path.name))
        yield event.image_result(str(path))



    @filter.command("自拍状态")
    async def cmd_status(self, event: AstrMessageEvent):
        stats = self.state.stats()
        last = time.strftime("%m-%d %H:%M", time.localtime(stats["last_at"])) if stats["last_at"] else "还没发过"
        cooldown = int(self._cfg("cooldown_minutes", DEFAULT_COOLDOWN) or 0)
        cooling = "冷却中" if self.state.in_cooldown(cooldown) else "可以发"
        group = "开" if bool(self._cfg("group_enabled", False)) else "关"
        yield event.plain_result(
            "【自拍状态】\n"
            f"档位：{self._cfg('lora_step', 12)}　权重：{self._cfg('lora_strength', 0.7)}\n"
            f"群聊生图：{group}　上一次：{last}\n"
            f"累计：{stats['total']} 张　当前：{cooling}\n"
            f"上次在干嘛：{stats['last_doing'] or '—'}"
        )

    @filter.command("自拍帮助")
    async def cmd_help(self, event: AstrMessageEvent):
        yield event.plain_result(
            "【自拍插件】\n"
            "/自拍　　　让她现在拍一张\n"
            "/自拍状态　看档位、权重、冷却、累计张数\n"
            "/鱼片　　　从鱼片文件夹发旧图（说人话也行：打开鱼片文件夹发几张）\n"
            "全部指令看 /help\n\n"
            "平时不用指令：聊到有意思的画面，她自己会决定拍一张。"
        )

    # ------------------------------------------------------------- 通知
    async def _notify_owner(self, event: AstrMessageEvent, path: Path, doing: str) -> None:
        owners = self._owner_ids()
        if not owners:
            return
        try:
            for qq in owners:
                await event.bot.api.call_action(
                    "send_private_msg",
                    user_id=int(qq),
                    message=[{"type": "text", "data": {"text": f"刚拍了一张：{doing}"}},
                             {"type": "image", "data": {"file": str(path)}}],
                )
        except Exception as exc:
            logger.debug(f"{TAG} 通知主人失败：{exc}")
