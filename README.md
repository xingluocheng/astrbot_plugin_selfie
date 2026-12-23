# 大肥鱼的自拍 · astrbot_plugin_selfie

> 聊天聊到有画面感的时候，她自己决定拍一张。

AstrBot 插件。日常对话里让她自己判断「这轮值不值得拍张照」，值得就自己写一条完整的英文提示词，
交给本地 ComfyUI + 她的专属 LoRA 出图，然后把图发出来。

不是关键词触发，也不是定时发图——**判断权在她手上**。

---

## 它做了什么

| 能力 | 说明 |
|---|---|
| **自主判断** | 每攒够 N 条消息，她读一遍最近聊天，判断有没有值得拍的画面（在吃什么、去了哪、什么天气、什么心情） |
| **自己写提示词** | 判断成立后由她自己写完整的英文生图提示词，含景别、姿势、表情、场景、光线 |
| **本地出图** | 调用本地 ComfyUI 桥接（OpenAI 兼容接口），用她的 LoRA 出图，一张约 15-30 秒 |
| **只说大概** | 发图时只配一句「她在干嘛」，不暴露提示词和参数 |
| **不发表情包** | 同一轮已经发了图，就把表情包去掉，免得一图一包刷屏 |
| **空间联动** | 主人发说说点单时，可以让她顺手画一张配图，画面按说说方向来 |
| **档位可调** | LoRA 用第几档、权重多少，都在配置里调，不重启生效 |

---

## 装之前要准备什么

```
1. 本地能出图           ComfyUI 装在跑，端口 8188
2. 一个桥接服务         把 ComfyUI 包成 OpenAI 兼容接口，默认 8190
3. 她的 LoRA            训练好的 safetensors，放进 ComfyUI 的 models/loras
4. 桥接支持按档位取权重  请求里带 lora_step / lora_strength 即可
```

### 出图环境怎么装（ComfyUI + 模型 + 链接）

**1. 装 ComfyUI（出图引擎，跑在 8188）**

| 方式 | 地址 | 说明 |
|---|---|---|
| 便携版（推荐） | https://github.com/Comfy-Org/ComfyUI/releases | 找 `ComfyUI_windows_portable_nvidia.7z`，解压后双击 `run_nvidia_gpu.bat`，默认端口 8188 |
| 源码版 | https://github.com/comfyanonymous/ComfyUI | `pip install -r requirements.txt` 后 `python main.py` |
| 国内镜像 | https://gitee.com/mirrors/comfyanonymous/ComfyUI | GitHub 慢时的替代 |

**2. 下载底模（放进 `ComfyUI/models/checkpoints/`）**

| 用途 | 文件名（必须是这个） | 下载 | 大小 |
|---|---|---|---|
| 日常出图（默认底模） | `Illustrious-XL-v1.1.safetensors` | https://huggingface.co/OnomaAIResearch/Illustrious-XL-v1.1 · 镜像 https://hf-mirror.com/OnomaAIResearch/Illustrious-XL-v1.1 | 6.6 GB |
| 插入类内容自动切用 | `hassakuXLIllustrious_v22.safetensors` | https://huggingface.co/John6666/hassaku-xl-illustrious-v22-sdxl · 原帖 https://civitai.com/models/1839084 | 6.6 GB |

- SDXL 检查点自带 VAE 和 CLIP，**不用另下**。
- hassaku 从仓库下下来文件名可能不一样，**改成上表的名字**（或改配置项 `insert_checkpoint` 对上即可）。
- 硬盘留 20 GB 以上；8 GB 显存能跑 `832x1152`。

**3. 放她的 LoRA（放进 `ComfyUI/models/loras/dafeiyu_il4/`）**

- 文件名 `dafeiyu_il4.safetensors`，档位文件 `dafeiyu_il4-000012.safetensors`（第 12 档），桥接按 `lora_step` 从这目录里取。
- 这是自己训练的 LoRA，没有公开下载。没有的话先用任意一个角色 LoRA 顶上，把 `bridge_url` 那头的常量改名就行。
- 想自己训：https://github.com/kohya-ss/sd-scripts （SDXL LoRA，8GB 显卡参数见插件作者的 `skills/sdxl-lora-8gb.md`）

**4. 桥接（包成 OpenAI 兼容接口，默认 8190）**

桥接不是本插件的一部分。它只要满足：`POST /v1/images/generations` 收 `prompt / size / steps / cfg / lora_step / lora_strength / checkpoint`，回 `b64_json`。最简的验证方式：

```bash
curl -X POST http://127.0.0.1:8190/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{"prompt":"dafeiyu, 1girl, solo, selfie","size":"832x1152","lora_step":12,"lora_strength":0.7}'
```

能返回 `b64_json` 就说明链路通了。

---

## 安装

### 方式一：从仓库地址装（推荐）

AstrBot 面板 → 插件 → **添加插件**，粘这一行：

```
https://github.com/xingluocheng/astrbot_plugin_selfie
```

装完列表里会出现「大肥鱼的自拍 1.0.0」。

### 方式二：手动

1. 把整个文件夹丢进 `AstrBot/data/plugins/`，重启 AstrBot。
2. 打开面板 → 插件 → **大肥鱼的自拍** → 配置。
3. **必填①：主人的 QQ**。留空会退回 AstrBot 管理员判定，而管理员默认是 `astrbot` 这个用户名，永远匹配不上 QQ 号。
4. ②机器人的 QQ 留空即可（自动用协议端登录号）。
5. 想让她在群里也发，把 ③群聊生图 打开；默认是关的。

---

## 指令

| 指令 | 作用 |
|---|---|
| `/自拍` | 让她现在拍一张，不受冷却限制 |
| `/自拍 <要求>` | 带上要求她就照做：景别、服装、地点、动作都能指定 |
| `/自拍状态` | 看档位、权重、群聊开关、冷却、累计张数、上次在干嘛 |
| `/自拍帮助` | 列出全部指令 |

### `/自拍` 会自己看上下文

不带任何参数时，她会先翻最近的聊天（默认 16 条，配置 `context_lines`），
把里面提到的地点、天气、服装、正在做的事拿来当画面：

```
你：周末想去河边玩，穿JK
她：好呀好呀
你：/自拍
    → 画成：河边 + JK 制服 + 站姿，而不是训练集那套半身室内
```

### 直接在指令后面提要求

```
/自拍 全身 水手服      → 全身 + 水手服 + 教室
/自拍 在咖啡店坐着      → 咖啡店 + 坐姿 + 捧着杯子
/自拍 睡衣 躺床上       → 换睡衣 + 躺着
/自拍 海边 黄昏         → 海边 + 逆光
```

带了要求时，要求优先于上下文；没说要求才从聊天里取。

### 不用指令也行

默认是「只用指令」模式，聊天时她不会自己拍。
想让她自己判断什么时候拍，把配置里的「自动判断」打开。

---

## 配置项

| 项 | 默认 | 说明 |
|---|---|---|
| `enabled` | 开 | 总开关 |
| `owner_ids` | 空 | **必填**，主人 QQ，多个用英文逗号 |
| `bot_ids` | 空 | 机器人 QQ，留空自动识别 |
| `group_enabled` | 关 | 群里允不允许生成图片 |
| `lora_step` | 12 | 用第几档 LoRA，12 是实测最像又不僵的一档 |
| `lora_strength` | 0.7 | 权重。0.7 自然、像生活照；0.85~1.0 身份更稳但构图端着 |
| `bridge_url` | `http://127.0.0.1:8190` | 生图接口 |
| `size` | `832x1152` | 出图尺寸，竖图最像手机自拍 |
| `steps` | 28 | 采样步数，20~32 |
| `cfg` | 5.5 | Illustrious 系底模建议 5~6，高了发僵 |
| `insert_checkpoint` | hassakuXLIllustrious_v22 | 插入类内容换用的底模，留空就不切换 |
| `ckpt_sticky_minutes` | 30 | 切入插入底模后沿用多久再切回默认；换底模一次要 80~160 秒，设 0 关掉粘滞 |
| `selfie_check_every` | 10 | 每多少条消息判断一次 |
| `cooldown_minutes` | 30 | 两次生成的最小间隔 |
| `send_probability` | 0.8 | 判断成立后真的发的概率 |
| `suppress_sticker` | 开 | 生图后不发表情包 |
| `qzone_attach` | 开 | 允许空间说说配图 |
| `notify_owner` | 关 | 生成后私聊通知主人 |
| `max_keep_images` | 200 | 本地最多留多少张 |

---

## 和空间插件怎么联动

装了 `astrbot_plugin_qzone_mood` 的话：

```
/空间 今天去了海边        → 先说文案，再让她画一张海边的照片当配图
/空间 今天去了海边 不带图  → 只发文字和表情包，不画
/空间 今天去了海边 带图    → 强制画一张
```

这条只在**主人点单**时生效；自动触发（难过、断粮、自由发帖）不会画图，省时间也省显卡。

---

## 版本历史

看 [CHANGELOG.md](CHANGELOG.md)，全版本改动只维护那一份。

---

## 相关插件

同一套工具箱，配合使用效果更好：

- [大肥鱼的空间](https://github.com/xingluocheng/astrbot_plugin_qzone_mood) —— 会自动发 QQ 空间说说，**本插件可给它配图**
- [大肥鱼的日记](https://github.com/xingluocheng/astrbot_plugin_diary) —— 把每天发生的事写成日记存到桌面
- [大肥鱼的亲密度](https://github.com/xingluocheng/astrbot_plugin_intimacy) —— 按聊天天数推进关系，主人恒定最高

---

## 许可

MIT
