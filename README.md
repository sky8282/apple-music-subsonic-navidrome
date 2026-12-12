<p align="center">
    <a href="https://youtu.be/GxZkXpaWXBI">
        <img src="https://markdown-videos-api.jorgenkh.no/youtube/GxZkXpaWXBI?width=1920&height=1080" width="100%" alt="Watch on YouTube">
    </a>
</p>

# 🍎 Apple Music to Subsonic / Navidrome Bridge
基于 FastAPI 构建的桥接服务。将 Apple Music 的曲库接入到支持 Subsonic / Navidrome 协议的第三方播放器（如 Feishin / ds one / 箭头音乐 等）中。

✨ 功能特性
1. 播放体验：模拟 Subsonic / Navidrome 接口协议，适配第三方音乐客户端。

2. 实时流媒体解密：从 wrapper 获取密钥后 Feishin 内部流式解密 ，非 Feishin 的播放器下载回本地临时文件夹后转发。

3. 元数据：采用 AMP-API + 网页脱壳爬虫 双引擎架构，抓取（US/CN区）歌手简介、封面及相关艺人。

4. 歌词与播放列表：支持 TTML 与双语歌词（翻译为算法添加逐字时间轴， Atmos 歌词已做偏移）。

5. 支持 SQLite 驱动的云端自建歌单双向同步。

6. Bearer Token 管理：自动检测并从苹果网页端获取有效 Bearer Token，过期/失效自动续期。

7. 激活空间声场需要加载本项目提供的 mpv ，并在 设置 - 播放 - MPV 可执行文件路径里加载。

8. Apple Music TTML 歌词与网易云曲目评论
* artist= 歌手名
* album= 专辑名
* title= 曲目名
* duration= 时长
* songCount= 曲目数量
* headers= 翻译语言区域 ( 如: headers=cn )
* 翻译利用算法增加了逐字时间轴
* 当 Apple Music 歌词获取失败回退获取网易云歌词
* 需要 Apple Music 会员的 Media-User-Token 与网易云 MUSIC_U

9. 自带歌词 api：

```text
/rest/ttml.view?title={title}&artist={artist}&album={album}&duration={duration}&headers=cn
```
10. 自带网易云曲目评论 api：
```text
/rest/ttml.view/comment
``` 

# 🛠️ 环境要求
1. Linux / macOS / Windows
2. Python 3.8+ (用于运行核心桥接服务)
3. Go 1.18+ (仅用于编译 Go 下载器核心，若已有对应架构的二进制文件则无需安装)
4. 必须具备苹果解密环境（ latest 版的 wrapper 与 wrapper 管理器）
* 此桥接服务使用：
  * Hiro 解密后端：https://github.com/SyngUp/Hiro
  * Hiro 管理器：https://github.com/sky8282/Hiro-manager
  * 解密模块：https://github.com/SyngUp/Rinha
  * Atoms 可视化参考与使用：https://github.com/itouakirai/am-hook
  * mpv-E-AC-3 JOC ：https://github.com/sky8282/mpv-joc-build
  * Feishin 原版：https://github.com/jeffvli/feishin



# 💻 📱 客户端推荐:
💻 电脑端：
```text
Feishin
```
📱 手机端：
```text
1. ds cloud （已改名 ds one）
2. 箭头音乐
```
# 🚀 部署与使用指南
### 📂 核心目录结构如下：
```text
/root/apple-bridge/
├── main.py                   # 桥接服务启动入口
├── subsonic.py               # Subsonic 核心路由
├── navidrome.py              # Navidrome 协议路由
├── apple_music_api.py        # 苹果 API 等功能核心
├── database.py               # 播放列表等 SQLite 数据库
├── fm.py                     # 获取 last.fm 的 session_key 
├── requirements.txt          # 项目依赖清单
├── user.txt                  # 用户鉴权账密配置，格式必须为: 账号:密码
├── data_cache.json           # 专辑数据缓存文件
├── temp_cache/               # 音频临时存放目录，3分钟后自动删除以保持服务器硬盘空间
└── config.yaml               # 填入 Apple Music 会员的 Media-User-Token 与网易云 MUSIC_U
```
### 1. 安装 Python 依赖：
```text
pip install -r requirements.txt --break-system-packages
```
### 2. 配置账号密码：
user.txt 的文件，请按照 用户名:密码 的格式写入，用于拦截播放器的非法请求，格式如下:
```text
sky666:sky666
```
### 3. 项目启动，默认端口 8880 ：
```text
python3 main.py
```
### 4. Last.fm 和 ListenBrainz 播放记录：
1. listenbrainz
```text
https://listenbrainz.org/profile
这里申请 ListenBrainz 的 token 并填入 config.yaml
```
2. last.fm
```text
https://www.last.fm/api/account/create
这里申请 last.fm 的 api_key 和 api_secret 并填入 config.yaml
```
```text
python fm.py
fm.py 里填入 api_key 和 api_secret
执行 python fm.py 获取 last.fm 的 session_key 并填入 config.yaml
注意：执行步骤按提示操作
last.fm 需要在config.ymal里填入 3 个 key
```

## 🧭 注意事项
### 1. 目录读写权限：
临时缓存 (./temp_cache)：程序会在运行目录下自动创建该文件夹用于存放下载的音频文件。<br>请确保运行此脚本的用户具有对当前目录的读写权限，否则流媒体转发将报 500 错误。

## ⚠️ 免责声明
### 1. 本项目仅供学习、研究和代码技术交流使用。
### 2. 严禁将本项目用于任何商业用途或大规模公开服务。
### 3. 使用本项目产生的一切后果及账号风险由使用者自行承担。

```mermaid
flowchart TD
    %% 核心节点定义
    Client["💻 📱 第三方播放器如:<br>💻: Feishin <br>📱: ds one<br>📱: 箭头音乐"]
    Bridge["🖥️ FastAPI 桥接服务"]

    %% 鉴权判定中心
    Auth{{"🛡️ 校验 user.txt<br>账号密码 与 Bearer Token"}}
    Router{"🔀 路由分发"}
    Unauthorized["⛔ 返回 401 Unauthorized<br>拒绝访问"]

    %% 元数据节点
    API["🍎 Apple Music API<br>(携带自动续期 Token)"]
    Spider["🕸️ 网页脱壳引擎<br>使用 CN / US 区域<br>抓取艺人介绍与相关艺人"]
    Format["🧩 解析并重组为<br>Subsonic / Navidrome 格式"]

    %% 流媒体节点
    Stream["🌊 流媒体处理"]
    Downloader["⚙️ Downloader<br>"]
    Temp["📁 写入 ./temp_cache 目录<br>(生成对应的 .m4a)"]
    Clean["🗑️ 3分钟后自动销毁文件<br>保护服务器硬盘存储"]

    %% 鉴权分支
    Client -->|"Subsonic / Navidrome 请求"| Bridge
    Bridge -->|"1. 拦截请求"| Auth
    Auth -->|"❌ 失败"| Unauthorized
    Auth -->|"✅ 成功"| Router

    %% 元数据分支
    Router -->|"2. 元数据请求<br>(专辑/歌手/相关艺人)"| API
    API -->|"❌ 触发国区阉割 / 404"| Spider
    API -->|"✅ 正常返回"| Format
    Spider --> Format
    Format --> Client

    %% 音频播放分支
    Router -->|"3. 播放请求<br>(/rest/stream)"| Stream
    Stream -->|"挂起当前 Python 线程<br>唤起进程"| Downloader
    Downloader -->|"下载 + 解密"| Temp
    Temp -->|"▶️ FileResponse<br>(支持 Accept-Ranges)"| Client

    %% 清理机制
    Temp -.->|"后台异步任务<br>(BackgroundTasks)"| Clean

    %% 样式定义
    style Client fill:#1c1c1e,stroke:#007AFF,color:#fff
    style Bridge fill:#2c2c2c,stroke:#fff,color:#fff
    style Auth fill:#FF9F0A,stroke:#fff,color:#000
    style Router fill:#1c1c1e,stroke:#007AFF,color:#fff
    style Unauthorized fill:#8B0000,stroke:#FF3B30,color:#fff
    style API fill:#1c1c1e,stroke:#007AFF,color:#fff
    style Spider fill:#3a3a3c,stroke:#FF3B30,color:#fff
    style Format fill:#007AFF,stroke:#007AFF,color:#fff
    style Stream fill:#1c1c1e,stroke:#007AFF,color:#fff
    style Downloader fill:#004d00,stroke:#30D158,color:#fff
    style Temp fill:#1c1c1e,stroke:#30D158,color:#fff
    style Clean fill:#3a3a3c,stroke:#FF9F0A,color:#fff
