#!/usr/bin/env bash
# =============================================================================
# vmx-demo.sh — 面试演示专用启动器
#
# 已知事实（基于实测）：
#   • 核心行情走腾讯(web.ifzq.gtimg.cn)，LLM 走 deepseek，两者在本机【直连即可达】，
#     不依赖任何代理。这是演示的“主干”，永远稳。
#   • 东方财富(push2.eastmoney.com)在本机网络里【必须走本地代理(127.0.0.1:7890)】，
#     直连会被重置(RemoteDisconnected)，代理客户端没在跑时就完全连不上。
#     东方财富只服务于“增强类”工具：北向资金 / 个股新闻 / 板块排行 / 市场扫描。
#
# 本脚本做的事：
#   1) 演示前连通性预检，把三个端点状态打印出来；
#   2) 若东方财富不可达，自动设置 VMAX_EASTMONEY_OFF=1，让运行时干净跳过它
#      （不再刷一堆网络报错），演示主干照常进行；
#   3) 启动 vmx。
#
# 想用上东方财富：让你的代理客户端(ClashX / Clash Verge / 等监听 7890 的程序)
# 保持运行并连接，再跑本脚本即可（预检会显示 ✅ GO）。
# =============================================================================
set -uo pipefail

# 切到项目根目录（无论从哪里调用）
cd "$(dirname "$0")"

echo "▶ 正在做演示前连通性预检..." >&2

# Python 负责网络探测：人类可读信息打到 stderr(终端可见)，最终机器标记(EASTMONEY=ON/OFF)打到 stdout(被捕获)
PREFLIGHT_OUT=$(./.venv/bin/python - <<'PY'
import os, sys, socket, requests

def host_listening(host, port, timeout=2.0):
    s = socket.socket(); s.settimeout(timeout)
    try:
        s.connect((host, port)); return True
    except OSError:
        return False
    finally:
        try: s.close()
        except OSError: pass

def reach(url, timeout):
    try:
        r = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
        return r.status_code < 500
    except Exception:
        return False

proxy_env = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "(无环境变量)"
proxy_up = host_listening("127.0.0.1", 7890)

print(f"  本机代理(127.0.0.1:7890)监听中: {'是' if proxy_up else '否（代理客户端未运行）'}", file=sys.stderr)
print(f"  代理环境变量: {proxy_env}", file=sys.stderr)

llm   = reach("https://api.deepseek.com", 10)
tenc  = reach("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000016,day,2026-08-07,2026-08-10,3,qfq", 10)
em    = reach("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=3&po=1&fid=f3&fs=m%3A0%2Bt%3A6&fields=f2%2Cf3%2Cf12%2Cf14", 8)

print(f"  [{'✅ GO  ' if llm  else '⚠️ FAIL'}] LLM 端点 api.deepseek.com", file=sys.stderr)
print(f"  [{'✅ GO  ' if tenc else '⚠️ FAIL'}] 腾讯行情 web.ifzq.gtimg.cn", file=sys.stderr)
print(f"  [{'✅ GO  ' if em   else '⚠️ FAIL'}] 东方财富 push2.eastmoney.com", file=sys.stderr)

if not llm or not tenc:
    print("❌ 主干(LLM / 腾讯行情)不通！请检查网络后重试，不要直接演示。", file=sys.stderr)
else:
    print("✅ 演示主干(行情+LLM+联网搜索)全部可达。", file=sys.stderr)
    if not em:
        if not proxy_up:
            print("ℹ️ 东方财富需代理且当前未运行 → 已自动跳过，增强类工具(北向/新闻/板块/扫描)将省略，不影响推荐结论。", file=sys.stderr)
            print("ℹ️ 想用东方财富：启动你的代理客户端(ClashX/Clash Verge 等，监听 7890)并保持连接，再重跑本脚本。", file=sys.stderr)
        else:
            print("⚠️ 代理已运行，但当前节点访问东方财富失败 → 请在代理客户端切换到一个能访问 eastmoney.com 的节点，再重跑本脚本。", file=sys.stderr)

# 机器标记给 bash 用于决定是否设置 VMAX_EASTMONEY_OFF
print("EASTMONEY=" + ("ON" if em else "OFF"))
PY
)

# 把标记解析出来
if printf '%s' "$PREFLIGHT_OUT" | grep -q "EASTMONEY=OFF"; then
  export VMAX_EASTMONEY_OFF=1
fi

# ---- 可选：开启行情缓存，重复/历史查询秒回且可离线 ----
export VIBE_TRADING_DATA_CACHE=1
export VIBE_TRADING_DATA_CACHE_ROOT="${HOME}/.vmx/cache/loaders"

# 把预检里 printf 到 stdout 的标记过滤掉，只把 stderr 上的人类信息已在上一步打印
echo "▶ 启动 vmx ..." >&2

# 默认进入交互式 chat（演示用）；也可传参，如：bash vmx-demo.sh -p "你的提问"
exec ./.venv/bin/vmx "${@:-chat}"
