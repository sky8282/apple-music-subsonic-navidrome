import os
import sys
import time
import uvicorn

def start_apple_music_bridge():
    try:
        print("\n" + "="*50)
        print("Apple Music Bridge 启动中...")
        print(f"启动时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
        print("服务已就绪...")
        print("="*50)
        uvicorn.run("subsonic:app", host="0.0.0.0", port=8880, reload=False)
    except KeyboardInterrupt:
        print("\n\n👋 服务已停止")
    except Exception as e:
        print(f"❌ 启动失败: {e}")
        sys.exit(1)

if __name__ == '__main__':
    start_apple_music_bridge()
