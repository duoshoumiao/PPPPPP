from collections import Counter, defaultdict
from typing import Any, Callable, Coroutine, Dict, List, Tuple, Union
from pathlib import Path
import math  
from .autopcr.model.custom import UnitAttribute 
from .autopcr.constants import DAILY_ORDER_KEY

from .autopcr.module.accountmgr import BATCHINFO, AccountBatch, TaskResultInfo, AccountException
from .autopcr.module.modulebase import eResultStatus
from .autopcr.util.draw_table import outp_b64, draw_table
from .autopcr.http_server.httpserver import HttpServer
from .autopcr.db.database import db
from .autopcr.module.accountmgr import Account, AccountManager, instance as usermgr
from .autopcr.module.pjjc_coord import (
    cron_guard,
    cron_is_busy,
    wait_cron_idle,
    mark_pjjc_active,
    mark_pjjc_inactive,
)
from .autopcr.model.requests import DomeMissionIndexRequest
from .autopcr.db.dbstart import db_start
from .autopcr.util.draw import instance as drawer
from .autopcr.util.excel_export import export_excel
import asyncio, datetime

from io import BytesIO
from PIL import Image
import nonebot
from nonebot import on_startup
import hoshino
from hoshino import HoshinoBot, Service, priv, R
from hoshino.util import escape
from hoshino.typing import CQEvent
from quart_auth import QuartAuth
from quart_rate_limiter import RateLimiter
from quart_compress import Compress
import secrets
from .autopcr.util.pcr_data import get_id_from_name
import traceback
from .autopcr.util.logger import instance as logger
import os # 新增：用于获取进程端口信息
import re
import requests
import socket
from typing import Optional
import inspect  # 新增这一行
from hoshino import log  # 确保 log 模块已导入
logger = log.new_logger('auto_pcr')  # 初始化日志记录器

# 控制台可能是 GBK(Windows)，print 里的 emoji(ℹ️⚠️❌ 等)直接写会抛
# UnicodeEncodeError 并中断模块级代码(导致 sv 注册失败)。这里改为替换不抛。
import sys
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, 'reconfigure'):
        try:
            _s.reconfigure(errors='replace')
        except Exception:
            pass


def _safe_print(msg: str):
    """GBK 控制台下打印 emoji 可能抛异常，这里永远不抛。

    本函数被 chuangrichang.py 等其它模块复用，那些模块可能未做
    stdout 重配置，所以不能假设 print 一定安全。
    """
    try:
        print(msg)
    except Exception:
        try:
            print(str(msg).encode('utf-8', 'replace').decode('utf-8', 'replace'))
        except Exception:
            pass

# ====================================================================
# 公网 IP 探测
# --------------------------------------------------------------------
# 原实现的问题：
#   1. 只探测 api.ipify.org / ipinfo.io / ifconfig.me 等境外站点，国内
#      网络经常全部超时；
#   2. 超时后回退到 UDP 探测，拿到的是内网 IP（比如 10.0.0.5），却仍然
#      当作公网 IP 返回；
#   3. generate_address() 于是抛 ValueError，返回占位字符串
#      "请手动填写公网IP:端口"，而这个占位符又被当成正常主机名拼进 URL，
#      导致 #配置日常 给出的网页地址彻底不可用；
#   4. 用 startswith("172.") 判断内网，会把 172.99.x.x 这类公网地址误判。
# 现在的策略（按优先级）：
#   ① cache/manual_address.txt 或环境变量 AUTOPCR_PUBLIC_IP 手工指定
#   ② hoshino.config.PUBLIC_ADDRESS
#   ③ 多源并发探测（含国内可直连站点），严格校验后返回公网 IP
#   ④ 内网 IP 兜底（同局域网可用，并明确提示需要端口映射）
# 全程不再返回"假公网 IP"，探测失败一律返回 None 交给上层处理。
# ====================================================================

MANUAL_ADDRESS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'cache', 'manual_address.txt')

PUBLIC_IP_TTL = 6 * 3600          # 自动探测结果在内存中缓存 6 小时
_public_ip_cache = {'ip': None, 'ts': 0.0}

# 纯文本/可正则提取的取 IP 接口，国内可直连的排在前面
_PUBLIC_IP_SOURCES = [
    'https://ip.3322.net',
    'https://myip.ipip.net',
    'https://api.ip.sb/ip',
    'https://ipv4.icanhazip.com',
    'https://ifconfig.me/ip',
    'https://api.ipify.org',
    'https://ipinfo.io/ip',
    'http://ip-api.com/line/?fields=query',
    'https://www.cloudflare.com/cdn-cgi/trace',   # 多行文本，含 ip= 字段
]


def _extract_ip(text: str) -> str:
    """从各种返回格式（纯文本 / JSON / 多行 trace）里提取 IPv4 字面量"""
    try:
        m = re.search(r'\b((?:\d{1,3}\.){3}\d{1,3})\b', str(text))
        return m.group(1) if m else ''
    except Exception:
        return ''


def _is_public_ipv4(ip: str) -> bool:
    """严格判断是否为可用公网 IPv4（排除内网/回环/链路本地/保留段）"""
    try:
        import ipaddress
        addr = ipaddress.ip_address(str(ip).strip())
    except Exception:
        return False
    if addr.version != 4:
        return False
    if (addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_multicast or addr.is_reserved or addr.is_unspecified):
        return False
    return bool(getattr(addr, 'is_global', True))


def _probe_public_ip(timeout: float = 6.0) -> str:
    """多源并发探测公网 IP，任意一个返回合法公网地址即采用"""
    try:
        import concurrent.futures
    except Exception:
        return ''

    def _fetch(url: str) -> str:
        try:
            r = requests.get(url, timeout=timeout,
                             headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
            if r.status_code != 200:
                return ''
            ip = _extract_ip(r.text)
            return ip if _is_public_ipv4(ip) else ''
        except Exception:
            return ''

    futs = []
    results = []
    try:
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(8, len(_PUBLIC_IP_SOURCES))) as ex:
            for url in _PUBLIC_IP_SOURCES:
                futs.append(ex.submit(_fetch, url))
            for fut in concurrent.futures.as_completed(futs, timeout=timeout + 2):
                try:
                    ip = fut.result()
                except Exception:
                    continue
                if ip:
                    results.append(ip)
    except Exception:
        pass
    finally:
        for fut in futs:
            try:
                fut.cancel()
            except Exception:
                pass

    if not results:
        return ''

    # 多数投票：本机若开着代理/VPN，部分源会返回代理出口 IP、部分返回真实
    # 公网 IP，这里取出现次数最多的那个（平票时按探测顺序先到者优先）。
    picked = max(results, key=lambda x: results.count(x))
    if len(set(results)) > 1:
        _safe_print(f'⚠️ 多个源返回了不同公网 IP: {sorted(set(results))}，采用多数结果 {picked}')
    return picked


def _get_lan_ip() -> str:
    """取本机内网 IPv4（仅用于兜底，不是公网 IP）"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(1.0)
            s.connect(('8.8.8.8', 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return ''


def get_public_ip(force: bool = False) -> Optional[str]:
    """获取本机公网 IPv4。

    探测失败返回 None（不再返回内网 IP 冒充公网地址）。
    force=True 忽略缓存重新探测。
    """
    import time as _time

    now = _time.time()
    if not force and _public_ip_cache['ip'] and now - _public_ip_cache['ts'] < PUBLIC_IP_TTL:
        return _public_ip_cache['ip']

    # ① 手工指定（环境变量或缓存目录下的文本文件，单行写 IP）
    manual = (os.getenv('AUTOPCR_PUBLIC_IP') or '').strip()
    if manual and not _is_public_ipv4(manual):
        _safe_print(f'⚠️ AUTOPCR_PUBLIC_IP 不是合法公网 IP，已忽略: {manual}')
        manual = ''
    if manual:
        _public_ip_cache.update({'ip': manual, 'ts': now})
        return manual

    # ② 多源并发探测
    ip = _probe_public_ip()
    if ip:
        _public_ip_cache.update({'ip': ip, 'ts': now})
        _safe_print(f'ℹ️ 自动探测到公网 IP: {ip}')
        return ip

    _safe_print('⚠️ 公网 IP 探测失败：所有接口均不可达（可能被墙或本机无外网出口）')
    return None



def get_hoshino_port() -> int:
    """获取当前运行的HoshinoBot实际使用的端口号"""
    try:
        # 尝试从HoshinoBot配置文件中获取端口
        from hoshino.config import __bot__ as bot_config
        port = bot_config.PORT
        # PORT 可能是 None / 字符串，这里统一校验成合法端口，避免生成 "IP:None"
        try:
            port_int = int(port)
        except (TypeError, ValueError):
            port_int = None
        if port_int and 0 < port_int < 65536:
            _safe_print(f"ℹ️ 从HoshinoBot配置中获取到端口: {port_int}")
            return port_int
        if port is not None:
            _safe_print(f"⚠️ 配置中的PORT不合法: {port!r}，尝试从进程获取端口")
    except ImportError:
        _safe_print("⚠️ 无法导入hoshino.config.__bot__，尝试从进程获取端口")
    except AttributeError:
        _safe_print("⚠️ 配置中没有PORT属性，尝试从进程获取端口")
    
    # 如果从配置文件获取失败，回退到原来的进程检测方法
    try:
        # psutil 之前从未 import，走到这条回退分支会 NameError；这里惰性导入
        import psutil
        # 获取当前进程ID
        current_pid = os.getpid()
        
        # 查找可能是HoshinoBot的Python进程
        for proc in psutil.process_iter(['pid', 'name', 'cmdline', 'connections']):
            try:
                # 排除当前进程和非Python进程
                if proc.info['pid'] == current_pid or 'python' not in proc.info['name'].lower():
                    continue
                
                # 检查命令行参数是否包含hoshino相关字样
                cmdline = ' '.join(proc.info['cmdline'] or [])
                if 'hoshino' not in cmdline.lower():
                    continue
                
                # 获取该进程监听的端口
                for conn in proc.info['connections'] or []:
                    if conn.status == 'LISTEN' and conn.laddr:
                        return conn.laddr.port
                        
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
                
    except Exception as e:
        _safe_print(f"⚠️ 无法从进程获取端口，使用默认8040。错误: {e}")
    
    return 8040  # 默认端口

def _read_manual_address() -> Optional[str]:
    """读取手工配置的对外地址。

    优先级：环境变量 AUTOPCR_PUBLIC_ADDRESS > cache/manual_address.txt
    支持两种写法：只写 IP（自动补当前端口），或直接写 "IP:端口"。
    """
    val = (os.getenv('AUTOPCR_PUBLIC_ADDRESS') or '').strip()
    if not val:
        try:
            if os.path.exists(MANUAL_ADDRESS_FILE):
                with open(MANUAL_ADDRESS_FILE, 'r', encoding='utf-8') as f:
                    val = (f.read().strip().splitlines() or [''])[0].strip()
        except Exception as e:
            _safe_print(f'⚠️ 读取 {MANUAL_ADDRESS_FILE} 失败: {e}')
    return val or None


def generate_address() -> Optional[str]:
    """生成 address（格式 '公网IP:端口'）；拿不到可用地址时返回 None。

    返回 None 由下方统一兜底（PUBLIC_ADDRESS 配置 → 内网 IP），
    绝不再返回"请手动填写…"这类占位文字，避免被拼进 URL。
    """
    port = get_hoshino_port()
    _safe_print(f'ℹ️ 检测到运行中HoshinoBot使用的端口: {port}')

    # ① 手工指定（IP 或 IP:端口）
    manual = _read_manual_address()
    if manual:
        if re.fullmatch(r'(?:\d{1,3}\.){3}\d{1,3}:\d+', manual):
            _safe_print(f'ℹ️ 使用手工配置地址: {manual}')
            return manual
        ip = _extract_ip(manual)
        if ip:
            addr = f'{ip}:{port}'
            _safe_print(f'ℹ️ 使用手工配置 IP: {addr}')
            return addr
        _safe_print(f'⚠️ 手工配置的地址无法解析，已忽略: {manual}')

    # ② 自动探测（严格校验公网 IP）
    public_ip = get_public_ip()
    if public_ip:
        return f'{public_ip}:{port}'

    # ③ 兜底：内网 IP（同局域网仍可访问，公网需自行端口映射）
    lan_ip = _get_lan_ip()
    if lan_ip:
        _safe_print(f'⚠️ 未取到公网 IP，暂用内网地址 {lan_ip}:{port}')
        _safe_print(f'   如需外网访问，请配置端口映射，或在 '
              f'{MANUAL_ADDRESS_FILE} 写入公网IP（或设置环境变量 AUTOPCR_PUBLIC_ADDRESS）')
        return f'{lan_ip}:{port}'

    return None

# ===== 自动获取 address =====
address = generate_address()

useHttps = False  # 默认HTTP

# address 仍为空时，依次尝试 hoshino 配置与内网地址兜底
if not address:
    try:
        from hoshino.config import PUBLIC_ADDRESS
        if PUBLIC_ADDRESS:
            address = str(PUBLIC_ADDRESS).strip()
            _safe_print(f'ℹ️ 使用 hoshino.config.PUBLIC_ADDRESS: {address}')
    except Exception:
        pass

if not address:
    lan_ip = _get_lan_ip()
    if lan_ip:
        address = f'{lan_ip}:{get_hoshino_port()}'
        _safe_print(f'⚠️ 未获取到公网 IP，使用内网地址: {address}')

if not address:
    # 极端情况：连内网 IP 都取不到，不阻塞模块加载，
    # 仅把对外地址留空，指令里会给出明确提示。
    address = ''
    _safe_print('❌ 无法确定对外访问地址，请在 cache/manual_address.txt 写入公网IP')

_safe_print(f"ℹ️ 当前address: {address or '(未配置)'}")

_scheme = "https://" if useHttps else "http://"
# address_ok: 是否拿到了可用的对外地址（False 时指令里给出明确提示，不拼出坏链接）
address_ok = bool(address)
# 统一带上 scheme，与原有下游用法（address + "login" 等）保持一致
address = (_scheme + address + "/daily/") if address else ''

# 便于指令里给用户提示：当前对外地址或配置指引
def address_hint() -> str:
    if address_ok:
        return address + "login"
    return ('❌ 机器人未获取到可用对外地址（公网IP探测失败）\n'
            f'请二选一后重启机器人：\n'
            f'1. 在 {MANUAL_ADDRESS_FILE} 写入一行公网IP（如 1.2.3.4）\n'
            f'2. 设置环境变量 AUTOPCR_PUBLIC_ADDRESS=1.2.3.4\n'
            f'当前端口: {get_hoshino_port()}')

server = HttpServer(qq_mod=True)
app = nonebot.get_bot().server_app
QuartAuth(app, cookie_secure=False)
RateLimiter(app)
Compress(app)
app.secret_key = secrets.token_urlsafe(16)  # cookie expires when reboot
app.register_blueprint(server.app)
# 自动换防停止事件字典，key: sender_qq, value: asyncio.Event  
_auto_def_stop_events = {}
_auto_regroup_stop_events = {}
prefix = '#'

sv_help = f"""
- 清日常创建    一切的开始
- {prefix}配置日常  查地址
- {prefix}清日常 [昵称] 无昵称则默认账号
- {prefix}设置默认账号 [昵称] 设置默认账号（不填昵称=查看当前）
- {prefix}映射 [别名] [账号名] 给账号设别名，之后用别名也能调用（不填=查看当前映射，如：{prefix}映射 涯 涯、虹夏）
- {prefix}清日常所有 清该qq号下所有号的日常
指令格式： 命令 昵称 参数，下述省略昵称，<>表示必填，[]表示可选，|表示分割
- {prefix}日常记录 查看清日常状态
- {prefix}日常报告 [0|1|2|3] 最近四次清日常报告
- {prefix}定时日志 查看定时运行状态
- {prefix}查角色 [昵称] 查看角色练度
- {prefix}查box [昵称|所有] [角色...] [全角色|全部] [字段...] 查询角色练度（读缓存，不登录；所有=全部账号，全角色/全部=全部角色，字段不写=显示全部，详见 {prefix}查box 帮助）
- {prefix}查缺角色 查看缺少的限定常驻角色
- {prefix}查ex装备 [会战] 查看ex装备库存
- {prefix}查探险编队 根据记忆碎片角色编队战力相当的队伍
- {prefix}查兑换角色碎片 [开换] 查询兑换特别角色的记忆碎片策略
- {prefix}查心碎 查询缺口心碎
- {prefix}查纯净碎片 查询缺口纯净碎片，国服六星+日服二专需求
- {prefix}查记忆碎片 [可刷取|大师币] 查询缺口记忆碎片，可按地图可刷取或大师币商店过滤
- {prefix}查装备 [<rank>] [fav] 查询缺口装备，rank为数字，只查询>=rank的角色缺口装备，fav表示只查询favorite的角色
- {prefix}刷图推荐 [<rank>] [fav] 查询缺口装备的刷图推荐，格式同上
- {prefix}公会支援 查询公会支援角色配置
- {prefix}卡池 查看当前卡池
- {prefix}半月刊
- {prefix}刷新box
- {prefix}查缺称号 查看缺少的称号
- {prefix}jjc透视 查前51名
- {prefix}pjjc透视 查前51名
- {prefix}jjc回刺 比如 #jjc回刺 19 2 就是打19 选择阵容2进攻
- {prefix}pjjc回刺 比如 #pjjc回刺 -1（或者不填） 就是打记录里第一条 
- {prefix}pjjc换防 将pjjc防守阵容随机错排
- {prefix}免费十连 <卡池id> 卡池id来自【{prefix}卡池】
- {prefix}来发十连 <卡池id> [抽到出] [单抽券|单抽] [编号小优先] [开抽] 赛博抽卡，谨慎使用。卡池id来自【{prefix}卡池】，[抽到出]表示抽到出货或达天井，默认十连，[单抽券]表示仅用厕纸，[单抽]表示宝石单抽，[标号小优先]指智能pickup时优先选择编号小的角色，[开抽]表示确认抽卡。已有up也可再次触发。
- {prefix}智能刷h图
- {prefix}智能刷外传
- {prefix}刷专二
- {prefix}查深域
- {prefix}强化ex装
- {prefix}合成ex装 
- {prefix}领小屋体力
- {prefix}公会点赞
- {prefix}领每日体力
- {prefix}领取礼物箱
- {prefix}查公会深域进度
- {prefix}收菜  探险续航哦
- {prefix}一键编队 1 1 [拉满] 队名1 星级角色1 星级角色2 ... 星级角色5 队名2 星级角色1 星级角色2 设置多队编队，一行一个队伍
- {prefix}识图   用于提取图中队伍
- {prefix}兑天井 卡池id 角色名 如 #兑天井 10283 火电  用 #卡池 获取ID  
- {prefix}拉角色练度 1 1 1 1 1 1 5 5 5 5 5 5 0 0 可可萝     #代表 等级 品级 ub s1 s2 ex 装备(左上到右下) 专武1 专武2 角色名（不输入则全选）  可选开关：自动拉等级 自动拉品级 自动专武1 使用原矿 自动购买记忆碎片 等级升至上限 一键升至上限（勾选后忽略前面数值，等级/品级/装备/技能/专武2直接拉满，专武1仍按数值）
- {prefix}大富翁  自动跑大富翁
- {prefix}商店购买 [上期|当期] 购买大富翁商店物品，默认购买当期
  示例：{prefix}商店购买 上期 | {prefix}商店购买所有 当期 （需要去批量运行里保存账号）
- {prefix}查玩家 uid
- {prefix}炼金 物贯 物贯 物贯 物贯 1 彩装ID +(不输入是查ID/看概率/炼成)  炼成之前去网站设置参数《1代表属性总值，需要自己改》
- {prefix}撤下会战ex装
- {prefix}撤下普通ex装
- {prefix}买记忆碎片 可可萝 5 0 开买 界限突破  #分别代表:角色 星级 专武 是否购买 是否突破
- {prefix}角色升星 5 忽略盈余 升至最高 佩可  #分别代表 星级 是否保留盈余如突破碎片 升到可升最高星 角色名
- {prefix}角色突破 忽略盈余 凯露 佩可（忽略盈余：选这个，碎片不溢出就不突破）
- {prefix}pjjc自动换防   
- {prefix}pjjc自动换组    需要网站设置多个队伍组 不需要队伍名   
- {prefix}挂地下城/会战/好友支援 [星级]角色1 [[星级]角色2]  设置角色为支援，星级可选(3/4/5)，如：#挂好友支援 3水电
- {prefix}一键穿ex +角色名 试穿/数字 1 2 3      数字0表示不改动    
- {prefix}添加好友
- {prefix}踢人 [账号昵称] <玩家UID> 将指定玩家移出当前账号所在公会（仅管理员）
- {prefix}公会成员 [账号昵称] 查看当前账号所在公会全体成员的昵称与UID
- {prefix}日常面板 [昵称] 查看日常功能开关及配置（图片版）  
- {prefix}日常详情 [昵称] 模块名 查看模块详细配置和可选值  
- {prefix}日常开启 [昵称] 模块名/序号 开启指定日常功能  
- {prefix}日常关闭 [昵称] 模块名/序号 关闭指定日常功能  
- {prefix}日常设置 [昵称] 模块序号 选项序号 值       设置模块子选项
- {prefix}定时面板 [昵称] 查看定时任务开关及时间  
- {prefix}定时详情 [昵称] 序号 查看定时任务详细配置和可选值  
- {prefix}定时开关 [昵称] 序号 切换定时任务开启/关闭  
- {prefix}定时设置 [昵称] 任务序号 选项序号 值   设置定时任务子选项
- {prefix}保存ex状态 保存当前所有角色的普通EX装备穿戴状态
- {prefix}恢复ex状态 恢复之前保存的普通EX装备穿戴状态
- {prefix}黎明界刷开局 公会名
- {prefix}清日常排序 5 1 3  (把1、3挪到5后面)
- {prefix}黎明界积分 查询黎明界累计积分/强化点数
- {prefix}我的支援 查询支援情况
- {prefix}职阶计算 <职能-节点-等级.星级> [...] 例如：攻击型-4-4.2 治疗型-所有-4.2
""".strip()

validate = ""

sv = Service(
    name="自动清日常",
    use_priv=priv.NORMAL,  # 使用权限
    manage_priv=priv.ADMIN,  # 管理权限
    visible=True,  # False隐藏
    enable_on_default=False,  # 是否默认启用
    bundle='pcr工具',  # 属于哪一类
    help_=sv_help  # 帮助文本
)

@on_startup
async def init():
    await db_start()
    from .autopcr.module.crons import queue_crons
    queue_crons()

class BotEvent:
    def __init__(self): ...
    async def finish(self, msg: str): ...
    async def send(self, msg: str): ...
    async def target_qq(self) -> str: ...
    async def group_id(self) -> str: ...
    async def send_qq(self) -> str: ...
    async def message(self) -> List[str]: ...
    async def message_raw(self) -> str: ...
    async def image(self) -> List[str]: ...
    async def is_admin(self) -> bool: ...
    async def is_super_admin(self) -> bool: ...
    async def get_group_member_list(self) -> List: ...
    async def call_action(self, *args, **kwargs) -> Dict: ...

class HoshinoEvent(BotEvent):
    def __init__(self, bot: HoshinoBot, ev: CQEvent):
        self.bot = bot
        self.ev = ev

        self.user_id = str(ev.user_id)

        self.at_sb = []
        self._message = []
        self._raw_message = ""
        self._image = []
        for m in ev.message:
            if m.type == 'at' and m.data['qq'] != 'all':
                self.at_sb.append(str(m.data['qq']))
            elif m.type == 'text':
                text = m.data['text']
                self._raw_message += text
                self._message += text.split()
            elif m.type == 'image':
                self._image.append(m.data['url'])

    async def get_group_member_list(self) -> List[Tuple[str, str]]: # (qq, nick_name)
        members = await self.bot.get_group_member_list(group_id=self.ev.group_id)
        ret = [(str(m['user_id']), m['card'] if m['card'] else m['nickname']) for m in members]
        ret = sorted(ret, key=lambda x: x[1])
        return ret

    async def target_qq(self):
        if len(self.at_sb) > 1:
            await self.finish("只能指定一个用户")

        return self.at_sb[0] if self.at_sb else str(self.user_id)
    
    async def send_qq(self):
        return self.user_id

    async def message(self):
        return self._message

    async def message_raw(self):
        return self._raw_message

    async def image(self):
        return self._image

    async def send(self, msg: str):
        msg = f"[CQ:reply,id={self.ev.message_id}]{msg}"
        await self.bot.send(self.ev, msg)

    async def finish(self, msg: str):
        await self.bot.finish(self.ev, msg)

    async def is_admin(self) -> bool:
        return priv.check_priv(self.ev, priv.ADMIN)

    async def is_super_admin(self) -> bool:
        return priv.check_priv(self.ev, priv.SU)

    async def group_id(self) -> str:
        return str(self.ev.group_id)

    async def call_action(self, action: str, **kwargs) -> Dict:
        return await self.bot.call_action(action, **kwargs)


def wrap_hoshino_event(func):
    async def wrapper(bot: HoshinoBot, ev: CQEvent, *args, **kwargs):
        await func(HoshinoEvent(bot, ev), *args, **kwargs)
    wrapper.__name__ = func.__name__
    return wrapper

async def check_validate(botev: BotEvent, qq: str, cnt: int = 1):
    from .autopcr.http_server.validator import validate_dict
    for _ in range(360):
        if qq in validate_dict and validate_dict[qq]:
            validate = validate_dict[qq].pop()
            status = validate.status
            if status == "ok":
                del validate_dict[qq]
                cnt -= 1
                if not cnt: break
                continue

            url = validate.url
            if not address_ok:
                await botev.send(
                    "pcr账号登录需要验证码，但机器人未配置可用的对外地址，"
                    "无法生成验证链接。\n" + address_hint())
                continue
            url = address + url.lstrip("/daily/")
            
            msg=f"pcr账号登录需要验证码，请点击以下链接在120秒内完成认证:\n{url}"
            await botev.send(msg)

        else:
            await asyncio.sleep(1)

async def is_valid_qq(qq: str):
    qq = str(qq)
    enable_groups = await sv.get_enable_groups()
    bot = nonebot.get_bot()
    if qq.startswith("g"):
        gid = qq.lstrip('g')
        return gid.isdigit() and int(gid) in enable_groups.keys()
    else:
        for group_id, self_ids in enable_groups.items():
            for self_id in self_ids:
                try:
                    members = await bot.get_group_member_list(group_id=group_id, self_id=self_id)
                    for member in members:
                        if qq == str(member['user_id']):
                            return True
                    break
                except Exception as e:
                    continue
        return False

def check_final_args_be_empty(func):
    async def wrapper(botev: BotEvent, *args, **kwargs):
        msg = await botev.message()
        if msg:
            await botev.finish("未知的参数：【" + " ".join(msg) + "】")
        await func(botev, *args, **kwargs)
    wrapper.__name__ = func.__name__
    return wrapper

async def get_folder_id(botev: BotEvent, folder_name: str) -> Union[str, None]:
    try:
        gid = await botev.group_id()
        resp = await botev.call_action('get_group_root_files', group_id=gid)
        folders = resp.get('folders', [])
        
        for folder in folders:
            if folder.get('folder_name') == folder_name:
                folder_id = folder.get('folder_id')
                return folder_id

        await botev.send(f"本群 {gid} 未找到「{folder_name}」，尝试创建...")
        create_resp = await botev.call_action(
            'create_group_file_folder',
            group_id=gid,
            folder_name=folder_name, # napcat
            name=folder_name # Lagrange
        )
        new_folder_id = create_resp.get('folder_id')
        if not new_folder_id:
            raise Exception("非管理员无法创建文件夹")
        return new_folder_id

    except Exception as e:
        await botev.send(f"获取或创建「{folder_name}」文件夹失败: {e}")
        return None

async def upload_excel(botev: BotEvent, data: BytesIO, filename: str, folder_name: str):  
    excel_R = R.get('autopcr', 'excel', filename)  
    path = Path(excel_R.path)  
    path.parent.mkdir(parents=True, exist_ok=True)  
      
    try:  
        with open(excel_R.path, 'wb') as f:  
            f.write(data.getbuffer())  
  
        gid = await botev.group_id()  
        folder_id = await get_folder_id(botev, folder_name)  
  
        upload_kwargs = {  
            'action': 'upload_group_file',  
            'group_id': gid,  
            'file': excel_R.path,  
            'name': filename  
        }  
        if folder_id:  
            upload_kwargs['folder'] = folder_id  
        else:  
            await botev.send(f"未能获取文件夹ID,上传到根目录")  
  
        await botev.call_action(**upload_kwargs)  
        sv.logger.info(f"✅ 上传成功: {filename}")  
          
        await asyncio.sleep(0.5)  
          
    finally:  
        if path.exists():  
            try:  
                path.unlink()  
                sv.logger.info(f"✅ 已删除临时文件: {path}")  
            except Exception as e:  
                sv.logger.error(f"❌ 删除临时文件失败: {path}, 错误: {e}")


from dataclasses import dataclass
@dataclass
class ToolInfo:
    name: str
    key: str
    config_parser: Callable[..., Coroutine[Any, Any, Any]]

tool_info: Dict[str, ToolInfo]= {}

def register_tool(name: str, key: str):
    def wrapper(func):
        tool_info[name] = ToolInfo(name=name, key=key, config_parser=func)
        async def inner(*args, **kwargs):
            await func(*args, **kwargs)

        inner.__name__ = func.__name__
        return inner
    return wrapper
    
# ===== 全局禁用指令功能 =====  
import json  
  
# 禁用列表持久化文件（跟随进程重启保留）  
_disabled_tools_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "disabled_tools.json")  
  
# 禁用/启用指令本身的名字，禁止被禁用（自我保护）  
DISABLE_CMD = "禁用"  
ENABLE_CMD = "启用"  
DISABLE_LIST_CMD = "禁用列表"  
  
def _load_disabled_tools() -> dict:  
    try:  
        with open(_disabled_tools_path, "r", encoding="utf-8") as f:  
            data = json.load(f)  
        # 兼容旧格式（list/set）：无留言，原因置空  
        if isinstance(data, list):  
            return {name: "" for name in data}  
        if isinstance(data, dict):  
            return {str(k): str(v) for k, v in data.items()}  
        return {}  
    except Exception:  
        return {}  
  
def _save_disabled_tools(d: dict):  
    try:  
        with open(_disabled_tools_path, "w", encoding="utf-8") as f:  
            json.dump(d, f, ensure_ascii=False)  
    except Exception as e:  
        logger.error(f"保存禁用列表失败: {e}")  
  
# 内存缓存，启动时加载一次：{功能名: 禁用原因}  
disabled_tools: dict = _load_disabled_tools() 

def wrap_accountmgr(func):
    async def wrapper(botev: BotEvent, *args, **kwargs):
        target_qq = await botev.target_qq()
        sender_qq = await botev.send_qq()

        if sender_qq != target_qq and not await botev.is_admin():
            await botev.finish("只有管理员可以操作他人账号")

        if target_qq not in usermgr.qids():
            await botev.finish(f"未找到{target_qq}的账号，请在群里发送  清日常创建")

        async with usermgr.load(target_qq, readonly=True) as accmgr:
            await func(botev = botev, accmgr = accmgr, *args, **kwargs)

    wrapper.__name__ = func.__name__
    return wrapper

def wrap_account(func):
    async def wrapper(botev: BotEvent, accmgr: AccountManager, *args, **kwargs):
        msg = await botev.message()

        alias = msg[0] if msg else ""
        all = False

        if alias == '所有':  
            del msg[0]  
            # 给查box 解析器留个标记：本次是“全部账号”，未指定角色时默认查全部角色
            if getattr(kwargs.get('tool'), 'key', '') == 'get_box_table':
                try:
                    botev._box_all_accounts = True
                except Exception:
                    pass
            apply = getattr(func, '_apply_all_accounts', None)  
            if apply is not None:  
                results = []  
                for one_alias in accmgr.accounts():  
                    try:  
                        async with accmgr.load(one_alias) as acc:  
                            results.append(await apply(acc, list(msg)))  
                    except Exception as e:  
                        results.append(f"【{escape(one_alias)}】失败: {e}")  
                await botev.finish("\n".join(results) if results else "没有可操作的账号")  
                return  
            alias = BATCHINFO  
            all = True
        elif alias == '批量':
            alias = BATCHINFO
            all = False
            del msg[0]
        elif alias not in accmgr.accounts():
            # 先按别名映射解析（网页显示名 / 手动设置的别名）
            resolved = accmgr.resolve_alias(alias)
            if resolved:
                alias = resolved
                del msg[0]
            else:
                alias = accmgr.default_account
        else:
            del msg[0]

        if alias != BATCHINFO and len(list(accmgr.accounts())) == 1:
            alias = list(accmgr.accounts())[0]

        if alias != BATCHINFO and alias not in accmgr.accounts():
            if alias:
                await botev.finish(f"未找到昵称为【{alias}】的账号（可发 {prefix}映射 查看/设置别名）")
            else:
                await botev.finish(f"存在多账号且未找到默认账号，请指定昵称")

        async with accmgr.load(alias, force_use_all=all) as acc:
            await func(botev = botev, acc = acc, *args, **kwargs)

    wrapper.__name__ = func.__name__
    return wrapper
    
def wrap_account_iter(apply_func):  
    """同 wrap_account，但 msg[0]=='所有' 时逐账号调用 apply_func(acc, msg)，不走 BATCH_RUNNER"""  
    def deco(func):  
        func._apply_all_accounts = apply_func  
        return wrap_account(func)  
    return deco    

def wrap_export(func):
    async def wrapper(botev: BotEvent, *args, **kwargs):
        msg = await botev.message()
        command = msg[0] if msg else ""

        export = False
        if command.startswith("导出"):
            msg[0] = msg[0].lstrip("导出")
            export = True

        await func(botev = botev, export = export, *args, **kwargs)

    wrapper.__name__ = func.__name__
    return wrapper

def wrap_group(func):
    async def wrapper(botev: BotEvent, *args, **kwargs):
        msg = await botev.message()
        command = msg[0] if msg else ""

        if command.startswith("群"):
            if not await botev.is_admin():
                await botev.finish("仅管理员可以操作群帐号")
            async def new_qq():
                return "g" + str(await botev.group_id())
            botev.target_qq = new_qq
            msg[0] = msg[0].lstrip("群")

        await func(botev = botev, *args, **kwargs)

    wrapper.__name__ = func.__name__
    return wrapper

def wrap_tool(func):  
    async def wrapper(botev: BotEvent, *args, **kwargs):  
        msg = await botev.message()  
        tool = msg[0] if msg else ""  
  
        for tool_name in tool_info:  
            if tool.startswith(tool_name):  
                tool = tool_name  
                msg[0] = msg[0].lstrip(tool_name)  
                if not msg[0]:  
                    del msg[0]  
                break  
        else:  
            await botev.finish(f"未找到工具【{tool}，请发送#帮助】")  
  
        # 禁用拦截：被管理员全局禁用的功能，直接返回提示（含留言原因）  
        if tool in disabled_tools:  
            reason = disabled_tools.get(tool, "")  
            if reason:  
                await botev.finish(f"功能【{tool}】已被管理员禁用\n原因：{reason}")  
            else:  
                await botev.finish(f"功能【{tool}】已被管理员禁用")
                
        tool = tool_info[tool]  
  
        await func(botev = botev, tool = tool, *args, **kwargs)

    wrapper.__name__ = func.__name__
    return wrapper

def wrap_config(func):
    async def wrapper(botev: BotEvent, tool: ToolInfo, *args, **kwargs):
        config = await tool.config_parser(botev)
        await func(botev = botev, tool = tool, config = config, *args, **kwargs)

    wrapper.__name__ = func.__name__
    return wrapper

def require_super_admin(func):
    async def wrapper(botev: BotEvent, *args, **kwargs):
        if await botev.target_qq() != await botev.send_qq() and not await botev.is_super_admin():
            await botev.finish("仅超级管理员调用他人")
        else:
            return await func(botev = botev, *args, **kwargs)

    wrapper.__name__ = func.__name__
    return wrapper

@sv.on_fullmatch(["帮助自动清日常", f"{prefix}帮助"])
@wrap_hoshino_event
async def bangzhu_text(botev: BotEvent):
    msg = outp_b64(await drawer.draw_msgs(sv_help.split("\n")))
    await botev.finish(msg)

@sv.on_fullmatch(f"{prefix}清日常所有")
@wrap_hoshino_event
@wrap_accountmgr
async def clean_daily_all(botev: BotEvent, accmgr: AccountManager):
    loop = asyncio.get_event_loop()
    task = []
    alias = []
    is_admin_call = await botev.is_admin()
    async def clean_daily_pre(alias: str):
        async with accmgr.load(alias) as acc:
            # 与自动换防/换组互斥：清日常期间让它们暂停，结束后继续
            async with cron_guard(acc.token):
                return await acc.do_daily(is_admin_call)

    for acc in accmgr.accounts():
        alias.append(escape(acc))
        task.append(loop.create_task(clean_daily_pre(acc)))

    try:
        alias_str = ','.join(alias)
        await botev.send(f"开始为{alias_str}清理日常")
    except Exception as e:  
        logger.exception(e)

    loop = asyncio.get_event_loop()
    loop.create_task(check_validate(botev, accmgr.qid, len(alias)))

    resps: List[TaskResultInfo] = await asyncio.gather(*task, return_exceptions=True)
    header = ["昵称", "清日常结果", "状态"]
    content = []
    for i, daily_result in enumerate(resps):
        if not isinstance(daily_result, Exception):
            content.append([alias[i], daily_result.get_result().get_last_result().log, "#" + daily_result.status.value])
        else:
            content.append([alias[i], str(daily_result), "#" + eResultStatus.ERROR.value])
    img = await drawer.draw(header, content)

    msg = outp_b64(img)
    await botev.send(msg)

@sv.on_fullmatch(f"{prefix}查禁用")
@wrap_hoshino_event
async def query_clan_battle_forbidden(botev: BotEvent):
    if not await botev.is_admin():
        await botev.finish("仅管理员可以调用")

    content = ["会战期间仅管理员调用"]
    for qq in usermgr.qids():
        async with usermgr.load(qq, readonly=True) as accmgr:
            for alias in accmgr.accounts():
                async with accmgr.load(alias, readonly=True) as acc:
                    if acc.is_clan_battle_forbidden():
                        content.append(f"{acc.qq}  {acc.alias} ")
    img = outp_b64(await drawer.draw_msgs(content))
    await botev.finish(img)

@sv.on_fullmatch(f"{prefix}查群禁用")
@wrap_hoshino_event
async def query_group_clan_battle_forbidden(botev: BotEvent):
    if not await botev.is_admin():
        await botev.finish("仅管理员可以调用")

    content = []
    header = ["昵称", "QQ", "账号", "会战调用"]
    members = await botev.get_group_member_list()
    for qq, name in members:
        if qq in usermgr.qids():
            async with usermgr.load(qq, readonly=True) as accmgr:
                for alias in accmgr.accounts():
                    async with accmgr.load(alias, readonly=True) as acc:
                        msg = "仅限管理员" if acc.is_clan_battle_forbidden() else ""
                        content.append([name, qq, alias, msg])
        else:
            content.append([name, qq, "" ,""])
    img = outp_b64(await drawer.draw(header, content))
    await botev.finish(img)

@sv.on_fullmatch(f"{prefix}查内鬼")
@wrap_hoshino_event
async def find_ghost(botev: BotEvent):
    msg = []
    for qq in usermgr.qids():
        if not await is_valid_qq(qq):
            msg.append(qq)
    if not msg:
        msg.append("未找到内鬼")
    await botev.finish(" ".join(msg))

@sv.on_fullmatch(f"{prefix}清内鬼")
@wrap_hoshino_event
async def clean_ghost(botev: BotEvent):
    msg = []
    for qq in usermgr.qids():
        if not await is_valid_qq(qq):
            msg.append(qq)
    if not msg:
        msg.append("未找到内鬼")
    else:
        for qq in msg:
            usermgr.delete(qq)
        msg = [f"已清除{len(msg)}个内鬼:"] + msg
    await botev.finish(" ".join(msg))

@sv.on_prefix(f"{prefix}禁用")  
@wrap_hoshino_event  
async def disable_tool(botev: BotEvent):  
    if not await botev.is_admin():  
        await botev.finish("仅管理员可以调用")  
  
    msg = await botev.message()  
    name = msg[0] if msg else ""  
    # 第一个参数之后的内容作为禁用留言原因  
    reason = " ".join(msg[1:]).strip() if len(msg) > 1 else ""  
  
    # #禁用列表 / #禁用（无参数）：查看当前禁用的功能及原因  
    if not name or name == "列表":  
        if disabled_tools:  
            lines = []  
            for t in sorted(disabled_tools):  
                r = disabled_tools[t]  
                lines.append(f"{t}（原因：{r}）" if r else t)  
            await botev.finish("当前已禁用的功能：\n" + "\n".join(lines))  
        else:  
            await botev.finish("当前没有被禁用的功能")  
  
    # 自我保护：禁止禁用本指令  
    if name in (DISABLE_CMD, ENABLE_CMD, DISABLE_LIST_CMD):  
        await botev.finish(f"不能禁用本指令【{name}】")  
  
    # 校验功能名是否存在  
    if name not in tool_info:  
        await botev.finish(f"未找到功能【{name}】，请发送#帮助查看功能名")  
  
    disabled_tools[name] = reason  
    _save_disabled_tools(disabled_tools)  
    if reason:  
        await botev.finish(f"已全局禁用功能【{name}】\n留言：{reason}")  
    else:  
        await botev.finish(f"已全局禁用功能【{name}】")
  
@sv.on_prefix(f"{prefix}启用")  
@wrap_hoshino_event  
async def enable_tool(botev: BotEvent):  
    if not await botev.is_admin():  
        await botev.finish("仅管理员可以调用")  
  
    msg = await botev.message()  
    name = msg[0] if msg else ""  
  
    if not name:  
        await botev.finish("请指定要启用的功能名，例如：#启用 清日常")  
  
    if name not in disabled_tools:  
        await botev.finish(f"功能【{name}】当前未被禁用")  
  
    disabled_tools.pop(name, None)  
    _save_disabled_tools(disabled_tools)  
    await botev.finish(f"已恢复功能【{name}】")

@sv.on_prefix(f"{prefix}清日常")
@wrap_hoshino_event
@wrap_accountmgr
@wrap_account
@check_final_args_be_empty
async def clean_daily_from(botev: BotEvent, acc: Account):
    alias = escape(acc.alias)
    try:
        await botev.send(f"开始为{alias}清理日常")
    except Exception as e:  
        logger.exception(e)

    try:
        is_admin_call = await botev.is_admin()

        loop = asyncio.get_event_loop()
        loop.create_task(check_validate(botev, acc.qq))

        # 清日常执行期间标记该账号忙碌，自动换防/换组会自动让路，
        # 清日常结束后再继续检测，避免两者抢占同一个账号的登录会话。
        async with cron_guard(acc.token):
            res = await acc.do_daily(is_admin_call)
        resp = res.get_result()
        img = await drawer.draw_tasks_result(resp)
        msg = f"{alias}"
        msg += outp_b64(img)
        await botev.send(msg)
    except Exception as e:
        await botev.send(f'{alias}: {e}')

@sv.on_prefix(f"{prefix}设置默认账号", f"{prefix}默认账号")
@wrap_hoshino_event
async def set_default_account_cmd(botev: BotEvent):
    """设置/查看默认账号。

    原生 autopcr 只有 Web 的 PUT /api/account 能改 default_account，但这个前端
    并没有暴露该控件，QQ 侧也没有对应指令，导致只能手改 cache/http_server/<qq>/secret。
    这里补一条指令，让用户自己就能设置。不填昵称 = 查看当前状态。
    """
    target_qq = await botev.target_qq()
    sender_qq = await botev.send_qq()
    if sender_qq != target_qq and not await botev.is_admin():
        await botev.finish("只有管理员可以操作他人账号")
        return
    if target_qq not in usermgr.qids():
        await botev.finish(f"未找到{target_qq}的账号，请先发送 清日常创建")
        return

    msg = await botev.message()
    alias = msg[0].strip() if msg else ""

    # 先只读看一眼当前状态，避免无谓加锁写盘
    async with usermgr.load(target_qq, readonly=True) as accmgr:
        accounts = list(accmgr.accounts())
        current = accmgr.default_account
        # 支持用别名/网页显示名指定账号
        alias = accmgr.resolve_alias(alias) or alias

    acc_str = "、".join(escape(a) for a in accounts) if accounts else "（无）"

    if not alias:
        cur_str = escape(current) if current else "（未设置）"
        await botev.finish(
            f"当前默认账号：【{cur_str}】\n账号列表：{acc_str}\n"
            f"用法：{prefix}设置默认账号 昵称"
        )
        return

    if alias not in accounts:
        await botev.finish(f"没有找到账号【{escape(alias)}】\n账号列表：{acc_str}")
        return

    # readonly=False，__aexit__ 检测到变化后会把 secret 落盘
    async with usermgr.load(target_qq) as accmgr:
        accmgr.set_default_account(alias)

    await botev.finish(
        f"✅ 默认账号已设为【{escape(alias)}】\n"
        f"以后直接发 {prefix}清日常（不带昵称）就会用它"
    )

@sv.on_prefix(f"{prefix}映射")
@wrap_hoshino_event
async def alias_map_cmd(botev: BotEvent):
    """账号别名映射：让「日常报告 涯」这种用简称/网页显示名的调用也能找到账号。

    用法：
        {prefix}映射                     查看当前映射
        {prefix}映射 涯 涯、虹夏          添加/更新（别名 -> 真实账号名）
        {prefix}映射 删除 涯              删除映射
    另外网页端「点击名称修改显示名」保存后也会自动同步到这里的别名。
    """
    target_qq = await botev.target_qq()
    sender_qq = await botev.send_qq()
    if sender_qq != target_qq and not await botev.is_admin():
        await botev.finish("只有管理员可以操作他人账号")
        return
    if target_qq not in usermgr.qids():
        await botev.finish(f"未找到{target_qq}的账号，请先发送 清日常创建")
        return

    msg = [m.strip() for m in await botev.message() if m.strip()]

    async with usermgr.load(target_qq, readonly=True) as accmgr:
        accounts = list(accmgr.accounts())
        amap = accmgr.alias_map()
    acc_str = "、".join(escape(a) for a in accounts) if accounts else "（无）"

    if not msg:
        if not amap:
            await botev.finish(
                f"当前没有任何映射\n账号列表：{acc_str}\n"
                f"用法：{prefix}映射 别名 账号名（例：{prefix}映射 涯 涯、虹夏）"
            )
            return
        lines = [f"{escape(k)} -> {escape(v)}" for k, v in amap.items()]
        await botev.finish("当前映射（别名 -> 账号名）：\n" + "\n".join(lines) + f"\n账号列表：{acc_str}")
        return

    if msg[0] in ("删除", "取消", "移除"):
        if len(msg) < 2:
            await botev.finish(f"用法：{prefix}映射 删除 别名")
            return
        alias = msg[1]
        async with usermgr.load(target_qq) as accmgr:
            removed = accmgr.remove_alias(alias)
        if not removed:
            await botev.finish(f"没有找到别名【{escape(alias)}】")
            return
        await botev.finish(f"✅ 已删除映射【{escape(alias)}】")
        return

    if len(msg) < 2:
        await botev.finish(
            f"用法：{prefix}映射 别名 账号名\n"
            f"例：{prefix}映射 涯 涯、虹夏\n账号列表：{acc_str}"
        )
        return

    alias, account = msg[0], msg[1]
    async with usermgr.load(target_qq) as accmgr:
        try:
            tip = accmgr.set_alias(alias, account)
        except AccountException as e:
            await botev.finish(f"{e}\n账号列表：{acc_str}")
            return
    await botev.finish(f"{tip}\n以后发 {prefix}日常报告 {escape(alias)} 等同于 {prefix}日常报告 {escape(account)}")

@sv.on_prefix(f"{prefix}日常报告所有")  
@wrap_hoshino_event  
@wrap_accountmgr  
async def clean_daily_result_all(botev: BotEvent, accmgr: AccountManager):  
    msg = await botev.message()  
    target = ' '.join(msg).strip() if msg else ""  
    header = ["昵称", "清日常结果", "状态"]  
    content = []  
    for alias in accmgr.accounts():  
        async with accmgr.load(alias, readonly=True) as acc:  
            resp = await acc.get_daily_result_from_id(0)  
            if not resp:  
                content.append([escape(acc.alias), "未找到日常报告", "#" + eResultStatus.SKIP.value])  
                continue  
            if target:  
                last = next((resp.result[k] for k in resp.order  
                             if resp.result[k].name == target or k == target), None)  
            else:  
                last = None  
                for key in reversed(resp.order):  
                    r = resp.result[key]  
                    if r.log == "功能未启用":  
                        continue  
                    if r.status.value == "跳过":  
                        continue  
                    last = r  
                    break  
            if last is None:  
                tip = f"未找到功能【{target}】" if target else "无已启用功能记录"  
                content.append([escape(acc.alias), tip, "#" + eResultStatus.SKIP.value])  
                continue  
            content.append([escape(acc.alias), last.log, "#" + last.status.value])  
    img = outp_b64(await drawer.draw(header, content))  
    await botev.finish(img)

@sv.on_prefix(f"{prefix}日常报告")
@wrap_hoshino_event
@wrap_accountmgr
@wrap_account
async def clean_daily_result(botev: BotEvent, acc: Account):
    result_id = 0
    msg = await botev.message()
    try:
        result_id = int(msg[0])
        del msg[0]
    except Exception as e:
        pass
    resp = await acc.get_daily_result_from_id(result_id)
    if not resp:
        await botev.finish("未找到日常报告")
    img = await drawer.draw_tasks_result(resp, skip_skipped=True)
    await botev.finish(outp_b64(img))

@sv.on_prefix(f"{prefix}日常记录")
@wrap_hoshino_event
@wrap_accountmgr
async def clean_daily_time(botev: BotEvent, accmgr: AccountManager):
    content = []
    for alias in accmgr.accounts():
        async with accmgr.load(alias, readonly=True) as acc:
            content += [[acc.alias, daily_result.time, "#" + daily_result.status.value] for daily_result in acc.get_daily_result_list()]

    if not content:
        await botev.finish("暂无日常记录")
    header = ["昵称", "清日常时间", "状态"]
    img = outp_b64(await drawer.draw(header, content))
    await botev.finish(img)

@sv.on_prefix(f"{prefix}定时日志")
@wrap_hoshino_event
async def cron_log(botev: BotEvent):
    from .autopcr.module.crons import CRONLOG_PATH, CronLog
    with open(CRONLOG_PATH, 'r') as f:
        msg = []
        for line in f.readlines():
            line = line.strip()
            if not line:
                continue
            try:
                msg.append(CronLog.from_json(line))
            except Exception:
                continue
    args = await botev.message()
    cur = datetime.datetime.now()
    if is_args_exist(args, '错误'):
        msg = [log for log in msg if log.status == eResultStatus.ERROR]
    if is_args_exist(args, '警告'):
        msg = [log for log in msg if log.status == eResultStatus.WARNING]
    if is_args_exist(args, '成功'):
        msg = [log for log in msg if log.status == eResultStatus.SUCCESS]
    if is_args_exist(args, '昨日'):
        cur -= datetime.timedelta(days=1)
        msg = [log for log in msg if log.time.date() == cur.date()]
    if is_args_exist(args, '今日'):
        msg = [log for log in msg if log.time.date() == cur.date()]

    msg = msg[-40:]
    msg = msg[::-1]
    msg = [str(log) for log in msg]
    if not msg:
        msg.append("暂无定时日志")
    img = outp_b64(await drawer.draw_msgs(msg))
    await botev.finish(img)

@sv.on_prefix(f"{prefix}定时状态")
@wrap_hoshino_event
async def cron_status(botev: BotEvent):
    from .autopcr.module.crons import CRONLOG_PATH, CronLog, eCronOperation
    with open(CRONLOG_PATH, 'r') as f:
        logs = [CronLog.from_json(line.strip()) for line in f.readlines()]
    cur = datetime.datetime.now()
    msg = await botev.message()
    if is_args_exist(msg, '昨日'):
        cur -= datetime.timedelta(days=1)
    start_logs = [log for log in logs if log.operation == eCronOperation.START and log.time.date() == cur.date()]
    finish_logs = [log for log in logs if log.operation == eCronOperation.FINISH and log.time.date() == cur.date()]
    status = Counter([log.status for log in finish_logs])
    msg = [f'今日定时任务：启动{len(start_logs)}个，完成{len(finish_logs)}个'] 
    msg += [f"{k.value}: {v}" for k, v in status.items()]
    # notice = [log for log in logs if log.status != eResultStatus.SUCCESS]
    # if notice:
        # msg += [""]
        # msg += [str(log) for log in notice]
    img = outp_b64(await drawer.draw_msgs(msg))
    await botev.finish(img)

@sv.on_prefix(f"{prefix}定时统计")
@wrap_hoshino_event
async def cron_statistic(botev: BotEvent):
    cnt_clanbattle = Counter()
    cnt = Counter()
    for qq in usermgr.qids():
        async with usermgr.load(qq, readonly=True) as accmgr:
            for alias in accmgr.accounts():
                async with accmgr.load(alias, readonly=True) as acc:
                    for i in range(1,5):
                        suf = f"cron{i}"
                        if acc.data.config.get(suf, False):
                            time = acc.data.config.get(f"time_{suf}", "00:00")
                            if time.count(":") == 2:
                                time = ":".join(time.split(":")[:2])
                            cnt[time] += 1
                            if acc.data.config.get(f"clanbattle_run_{suf}", False):
                                cnt_clanbattle[time] += 1

    content = [[k, str(v), str(cnt_clanbattle[k])] for k, v in cnt.items()]
    content = sorted(content, key=lambda x: x[0])
    content.append(["总计", str(sum(cnt.values())), str(sum(cnt_clanbattle.values()))])
    header = ["时间", "定时任务数", "公会战任务数"]

    img = outp_b64(await drawer.draw(header, content))
    await botev.finish(img)

@sv.on_fullmatch(f"{prefix}配置日常")
@wrap_hoshino_event
async def config_clear_daily(botev: BotEvent):
    await botev.finish(address_hint())


async def send_llonebot_forward(botev, alias: str, content: str):
    """
    LLOneBot专用合并转发函数（修正版，固定3段，每段34行）
    参数:
        botev: 事件对象
        alias: 显示名称
        content: 要发送的内容
    """
    try:
        # 1. 安全获取所有必要参数
        bot = getattr(botev, 'bot', None)
        if not bot:
            raise ValueError("无法获取bot实例")

        # 获取机器人ID（带默认值）
        bot_id = str(getattr(bot, 'self_id', '10000'))

        # 安全获取source_id（处理协程、方法和属性三种情况）
        async def safe_get_id(attr_name: str) -> int:
            attr = getattr(botev, attr_name, None)
            if attr is None:
                return None
            if inspect.iscoroutinefunction(attr):  # 协程函数
                try:
                    result = await attr()
                    return int(result)
                except Exception as e:
                    logger.error(f"获取{attr_name}失败(协程): {str(e)}")
                    return None
            elif callable(attr):  # 普通方法
                try:
                    return int(attr())
                except Exception as e:
                    logger.error(f"获取{attr_name}失败(方法): {str(e)}")
                    return None
            else:  # 普通属性
                try:
                    return int(attr)
                except Exception as e:
                    logger.error(f"获取{attr_name}失败(属性): {str(e)}")
                    return None

        # 优先尝试获取群号，失败则获取用户QQ号
        group_id = await safe_get_id('group_id')
        user_id = await safe_get_id('user_id')
        source_id = group_id or user_id
        if not source_id:
            raise ValueError("无法获取消息来源ID")

        message_type = "group" if group_id else "private"

        # 2. 分割内容为3段，每段34行
        lines = str(content).splitlines()
        total_lines = len(lines)
        chunk_size = 34  # 每段34行
        num_chunks = 3  # 分成3段

        # 计算实际分段（如果总行数不足，则按实际行数分割）
        messages = []
        for i in range(num_chunks):
            start = i * chunk_size
            end = (i + 1) * chunk_size if (i + 1) * chunk_size <= total_lines else total_lines
            chunk = lines[start:end]
            if not chunk:  # 如果最后一段是空的，跳过
                continue
            messages.append({
                "type": "node",
                "data": {
                    "name": str(alias),
                    "uin": bot_id,
                    "content": "\n".join(chunk).strip()
                }
            })

        # 3. 发送消息
        if message_type == "group":
            await bot.send_group_forward_msg(
                group_id=int(source_id),
                messages=messages
            )
        else:
            for msg in messages:
                await bot.send_private_msg(
                    user_id=int(source_id),
                    message=msg["data"]["content"]
                )
                await asyncio.sleep(0.5)  # 防止消息速率限制
                
    except Exception as e:
        logger.error(f"合并转发失败: {str(e)}")
        # 降级为普通消息发送
        try:
            # 直接发送原始内容，分成3段
            lines = str(content).splitlines()
            total_lines = len(lines)
            chunk_size = 34
            num_chunks = 3

            for i in range(num_chunks):
                start = i * chunk_size
                end = (i + 1) * chunk_size if (i + 1) * chunk_size <= total_lines else total_lines
                chunk = lines[start:end]
                if not chunk:
                    continue
                await botev.send("\n".join(chunk).strip())
                await asyncio.sleep(0.5)
        except Exception as fallback_error:
            logger.error(f"降级发送也失败: {str(fallback_error)}")

def _get_daily_modules(acc: Account):  
    """获取已实现的日常模块列表（带序号），返回 [(idx, module), ...]"""  
    modules = acc.modules_list.get_modules_list('daily')  
    return [(i + 1, m) for i, m in enumerate(m for m in modules if m.implmented)]  
  
def _match_modules(targets: list, indexed_modules: list):  
    """  
    根据用户输入匹配模块，支持序号、精确name、精确key、模糊name。  
    返回 (success_list, failed_list)  
    """  
    # 建立索引  
    idx_map = {idx: m for idx, m in indexed_modules}  
    name_map = {}  
    key_map = {}  
    for idx, m in indexed_modules:  
        if m.name:  
            name_map[m.name] = (idx, m)  
        key_map[m.key] = (idx, m)  
  
    success = []  
    failed = []  
  
    for target in targets:  
        target = target.strip()  
        if not target:  
            continue  
  
        matched = None  
  
        # 1. 纯数字 -> 按序号  
        if target.isdigit():  
            num = int(target)  
            if num in idx_map:  
                matched = (num, idx_map[num])  
            else:  
                failed.append(f"{target}(序号不存在)")  
                continue  
        # 2. 精确匹配 key  
        elif target in key_map:  
            matched = key_map[target]  
        # 3. 精确匹配 name  
        elif target in name_map:  
            matched = name_map[target]  
        else:  
            # 4. 模糊匹配 name  
            fuzzy = [(idx, m) for idx, m in indexed_modules if m.name and target in m.name]  
            if len(fuzzy) == 1:  
                matched = fuzzy[0]  
            elif len(fuzzy) > 1:  
                names = ', '.join(f"{idx}.{m.name}" for idx, m in fuzzy)  
                failed.append(f"{target}(匹配多个: {names})")  
                continue  
            else:  
                failed.append(f"{target}(未找到)")  
                continue  
  
        success.append(matched)  
  
    return success, failed  

@sv.on_prefix(f"{prefix}")
@wrap_hoshino_event
@wrap_export  # 确保该装饰器会注入export参数
@wrap_group
@wrap_tool
@wrap_accountmgr
@wrap_account
@wrap_config
@check_final_args_be_empty
async def tool_used(botev: CQEvent, tool, config: Dict[str, str], acc, export: bool = False):  # 增加export参数
    """
    任务执行主函数
    参数:
        botev: CQEvent事件对象
        tool: 工具对象
        config: 配置字典
        acc: 账号对象
        export: 是否导出为Excel（由装饰器注入）
    """
    alias = getattr(acc, 'alias', '未知账号')
    try:
        # 原有逻辑（任务执行）
        loop = asyncio.get_event_loop()
        loop.create_task(check_validate(botev, getattr(acc, 'qq', '')))
        
        is_admin_call = await botev.is_admin()
        resp = await acc.do_from_key(config, getattr(tool, 'key', ''), is_admin_call)
        if isinstance(resp, List):
            resp = resp[0]
        resp = resp.get_result()
        
        # 处理导出逻辑
        if export:
            # 导出为Excel
            data = await export_excel(resp.table)
            timestamp = db.format_time_safe(datetime.datetime.now())
            await upload_excel(botev, data, f"{tool.name}_{alias}_{timestamp}.xlsx", 'autopcr')
        else:
            # 仅对查公会深域进度工具生成图片
            if tool.key in ["find_clan_talent_quest", "get_box_table", "search_unit", "find_talent_quest", "one_click_ex_equip", "labyrinth_point_query", "get_my_support", "role_mission_get", "get_clan_support_unit"]:
                if tool.key == "get_box_table":
                    # 查box 返回嵌套表头（账号信息 + 每个角色一组字段），通用渲染画不出来，这里单独渲染
                    imgs = _build_box_images(resp)
                    if not imgs:
                        # 无缓存 / 出错时没有表格数据，退回通用渲染（会把日志里的提示画出来）
                        imgs = [await drawer.draw_task_result(resp)]
                    total = len(imgs)
                    # 全部账号/批量运行时 alias 是 BATCH_RUNNER，直接显示不好看
                    title = "全部账号" if alias == BATCHINFO else f"{alias}"
                    for idx, img in enumerate(imgs):
                        msg = title
                        if total > 1:
                            msg += f"（{idx + 1}/{total}）"
                        msg += outp_b64(img)
                        await botev.send(msg)
                        if idx + 1 < total:
                            await asyncio.sleep(0.5)
                else:
                    # 生成深域进度图片
                    img = await drawer.draw_task_result(resp)
                    msg = f"{alias}"
                    msg += outp_b64(img)
                    await botev.send(msg)
            else:
                # 其他工具保持原有文本处理逻辑
                result_text = str(resp.log) if hasattr(resp, 'log') else str(resp)
                result_text = result_text.replace('\\n', '\n').replace('\n', '\n')
                await send_llonebot_forward(botev, alias, result_text)

    except Exception as e:
        error_msg = f"{alias} 任务执行失败（如果是指令+所有必须去网站-批量运行-BATCH_RUNNER 里保存队伍）：{str(e)[:500]}"
        try:
            await botev.send(error_msg)
        except:
            logger.error("发送错误消息失败")

@sv.on_fullmatch(f"{prefix}卡池")
@wrap_hoshino_event
async def gacha_current(botev: BotEvent):
    msg = '\n'.join(db.get_mirai_gacha())
    await botev.send("请稍等")
    await botev.finish(msg)

def is_args_exist(msg: List[str], key: str):
    if key in msg:
        msg.remove(key)
        return True
    return False

def recover_text_by_tokens(raw_text: str, tokens: List[str]) -> str:
    if not tokens:
        return ""
    pattern = r"\s+".join(re.escape(token) for token in tokens)
    match = re.search(pattern, raw_text, flags=re.S)
    if match:
        return raw_text[match.start():match.end()]
    return " ".join(tokens)

@register_tool("公会支援", 'get_clan_support_unit')
async def clan_support(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("查心碎", "get_need_xinsui")
async def find_xinsui(botev: BotEvent):
    return {}

@register_tool("jjc回刺", "jjc_back")
async def jjc_back(botev: BotEvent):
    msg = await botev.message()
    await botev.send("请稍等")
    opponent_jjc_rank = -1
    opponent_jjc_attack_team_id = 1
    try:
        opponent_jjc_rank = int(msg[0])
        del msg[0]
    except:
        pass
    try:
        opponent_jjc_attack_team_id = int(msg[0])
        del msg[0]
    except:
        pass
    config = {
        "opponent_jjc_rank": opponent_jjc_rank,
        "opponent_jjc_attack_team_id": opponent_jjc_attack_team_id,
    }
    return config
    
@register_tool("一键编队", "set_my_party2")
async def set_my_party_multi(botev: BotEvent):
    await botev.send("请稍等")
    raw_msg = await botev.message_raw()
    msg = await botev.message()
    party_start_num = 1
    tab_start_num = 1
    is_to_max = False
    try:
        tab_start_num = int(msg[0])
        del msg[0]
    except:
        pass
    try:
        party_start_num = int(msg[0])
        del msg[0]
    except:
        pass
    try:
        is_to_max = is_args_exist(msg, '拉满')
    except:
        pass

    teams_text = recover_text_by_tokens(raw_msg, msg)
    config = {
        "tab_start_num2": tab_start_num,
        "party_start_num2": party_start_num,
        "set_my_party_text2": teams_text,
        "set_my_party2_to_max": is_to_max,
    }
    del msg[:]
    return config

 
@register_tool("导入编队", "set_my_party")
async def set_my_party(botev: BotEvent):
    msg = await botev.message()
    await botev.send("请稍等")
    party_start_num = 1
    tab_start_num = 1
    try:
        tab_start_num = int(msg[0])
        del msg[0]
    except:
        pass
    try:
        party_start_num = int(msg[0])
        del msg[0]
    except:
        pass
    units = []
    unknown_units = []
    for _ in range(5):
        try:
            unit_name = msg[0]
            unit = get_id_from_name(unit_name)
            if unit:
                units.append(unit)
            else:
                unknown_units.append(unit_name)
            del msg[0]
        except:
            pass
    if unknown_units:
        await botev.finish(f"未知昵称{', '.join(unknown_units)}")
    config = {
        "tab_start_num": tab_start_num,
        "party_start_num": party_start_num,
    }
    return config

async def get_pic(address: str):
    return await (await aiorequests.get(address, timeout=6)).content

@sv.on_prefix(f"{prefix}识图")
@wrap_hoshino_event
async def ocr_team(botev: BotEvent):
    try:
        from hoshino.modules.priconne.arena import getBox, get_pic
    except ImportError:
        try:
            from hoshino.modules.priconne.arena.old_main import getBox, get_pic
        except ImportError:
            await botev.finish("未安装怎么拆截图版，无法使用识图")
            return

    msg = await botev.message()  
    has_label = bool(msg)          # 记录用户是否提供了队伍名  
    team_label = "队伍"  
    if msg:  
        team_label = msg[0]
  
    img_urls = await botev.image()  
    if not img_urls:  
        await botev.finish("未识别到图片!")

    result = []
    for id, img_url in enumerate(img_urls):
        try:
            image = Image.open(BytesIO(await get_pic(img_url)))
        except Exception as e:
            await botev.send(f"图片{id+1}下载失败: {e}")
            continue
        box, s = await getBox(image)
        await botev.send(f"图片{id+1}识别结果: {s}")
        if not box:
            await botev.send(f"图片{id+1}未识别到任何队伍！")
            continue
        result += box

    if not result:
        await botev.finish("未识别到任何队伍！")

    if has_label:  
        msg = f"{prefix}一键编队 4 1\n" + "\n".join(  
                f"{team_label}{id+1} {' '.join(db.get_unit_name(uid * 100 + 1) for uid in team)}"  
                for id, team in enumerate(result)  
        )  
    else:  
        msg = "\n".join(  
                " ".join(db.get_unit_name(uid * 100 + 1) for uid in team)  
                for team in result  
        )  
    await botev.finish(msg)

@register_tool("pjjc回刺", "pjjc_back")
async def pjjc_back(botev: BotEvent):
    msg = await botev.message()
    await botev.send("请稍等")
    opponent_pjjc_rank = -1
    opponent_pjjc_attack_team_id = 1
    try:
        opponent_pjjc_rank = int(msg[0])
        del msg[0]
    except:
        pass
    try:
        opponent_pjjc_attack_team_id = int(msg[0])
        del msg[0]
    except:
        pass
    config = {
        "opponent_pjjc_rank": opponent_pjjc_rank,
        "opponent_pjjc_attack_team_id": opponent_pjjc_attack_team_id,
    }
    return config

@register_tool("jjc透视", "jjc_info")
async def jjc_info(botev: BotEvent):
    use_cache = True
    msg = await botev.message()
    await botev.send("请稍等")
    try:
        use_cache = not is_args_exist(msg, 'flush')
    except:
        pass
    config = {
        "jjc_info_cache": use_cache,
    }
    return config

@register_tool("pjjc透视", "pjjc_info")
async def pjjc_info(botev: BotEvent):
    use_cache = True
    msg = await botev.message()
    await botev.send("请稍等")
    try:
        use_cache = not is_args_exist(msg, 'flush')
    except:
        pass
    config = {
        "pjjc_info_cache": use_cache,
    }
    return config

@register_tool("查记忆碎片", "get_need_memory")
async def find_memory(botev: BotEvent):
    memory_demand_consider_unit = '所有'
    msg = await botev.message()
    await botev.send("请稍等")
    try:
        if is_args_exist(msg, '可刷取'):
            memory_demand_consider_unit = '地图可刷取'
        elif is_args_exist(msg, '大师币'):
            memory_demand_consider_unit = '大师币商店'
    except:
        pass
    config = {
        "memory_demand_consider_unit": memory_demand_consider_unit,
    }
    return config

@register_tool("查纯净碎片", "get_need_pure_memory")
async def find_pure_memory(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("查sp碎片", "get_need_sp_memory")
async def find_sp_memory(botev: BotEvent):
    return {}

@register_tool("返钻", "return_jewel")
async def return_jewel(botev: BotEvent):
    return {}

@register_tool(f"来发十连", "gacha_start")
@require_super_admin
async def shilian(botev: BotEvent):
    await botev.send("请稍等")
    cc_until_get = False
    pool_id = ""
    really_do = False
    single_ticket = False
    single = False
    small_first = False
    msg = await botev.message()
    try:
        pool_id = msg[0]
        del msg[0]
    except:
        pass

    try:
        cc_until_get = is_args_exist(msg, '抽到出')
    except:
        pass

    try:
        really_do = is_args_exist(msg, '开抽')
    except:
        pass

    try:
        single_ticket = is_args_exist(msg, '单抽券')
    except:
        pass

    try:
        single = is_args_exist(msg, '单抽')
    except:
        pass

    try:
        small_first = is_args_exist(msg, '编号小优先')
    except:
        pass

    current_gacha = {gacha.split(':')[0]: gacha for gacha in db.get_cur_gacha()}

    if pool_id not in current_gacha:
        await botev.finish(f"未找到该卡池{pool_id}")

    pool_id = current_gacha[pool_id]

    if single_ticket and single:
        await botev.finish("单抽券和单抽只能选一个")

    gacha_method = "十连"
    if single_ticket:
        gacha_method = "单抽券"
    elif single:
        gacha_method = "单抽"

    if not really_do:
        msg = f"卡池{pool_id}\n"
        if cc_until_get:
            msg += "抽到出\n"
        if small_first:
            msg += "编号小优先\n"
        msg += f"{gacha_method}\n"
        msg += "确认无误，消息末尾加上【开抽】即可开始抽卡"
        await botev.finish(msg)

    config = {
        "pool_id": pool_id,
        "cc_until_get": cc_until_get,
        "gacha_method": gacha_method,
        "gacha_start_auto_select_pickup_min_first": small_first,
    }
    return config

@register_tool(f"查装备", "get_need_equip")
async def find_equip(botev: BotEvent):
    await botev.send("请稍等")
    like_unit_only = False
    start_rank = None
    msg = await botev.message()
    try:
        like_unit_only = is_args_exist(msg, 'fav')
    except:
        pass

    try:
        start_rank = int(msg[0])
        del msg[0]
    except:
        pass


    config = {
        "start_rank": start_rank,
        "like_unit_only": like_unit_only
    }
    return config

@register_tool(f"刷图推荐", "get_normal_quest_recommand")
async def quest_recommand(botev: BotEvent):
    await botev.send("请稍等")
    like_unit_only = False
    start_rank = None
    msg = await botev.message()
    try:
        like_unit_only = is_args_exist(msg, 'fav')
    except:
        pass
    try:
        start_rank = int(msg[0])
        del msg[0]
    except:
        pass

    config = {
        "start_rank": start_rank,
        "like_unit_only": like_unit_only
    }
    return config


@register_tool("pjjc换防", "pjjc_def_shuffle_team")
async def pjjc_def_shuffle_team(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("pjjc换攻", "pjjc_atk_shuffle_team")
async def pjjc_atk_shuffle_team(botev: BotEvent):
    await botev.send("请稍等")
    return {}
    
@register_tool("查玩家", "query_player_profile")
async def query_player_profile(botev: BotEvent):
    await botev.send("请稍等")
    msg = await botev.message()
    target_viewer_id = ""
    try:
        target_viewer_id = msg[0]
        del msg[0]
    except:
        await botev.finish("请输入玩家ID")
    
    if not target_viewer_id.isdigit():
        await botev.finish("玩家ID必须是数字")
    
    config = {
        "target_viewer_id": target_viewer_id
    }
    return config
    
@register_tool("查缺角色", "missing_unit")
async def find_missing_unit(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("查缺称号", "missing_emblem")
async def find_missing_emblem(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("合成ex装", "ex_equip_rank_up")  
async def ex_equip_rank_up(botev: BotEvent):  
    await botev.send("请稍等")  
    msg = await botev.message()  
      
    # 解析装备种类参数  
    kinds = []  
    available_kinds = ['粉', '会战金', '普通金', '会战银']  
      
    for kind in available_kinds:  
        if kind in msg:  
            kinds.append(kind)  
            msg.remove(kind)  
      
    # 如果没有指定种类，默认全部  
    if not kinds:  
        kinds = available_kinds  
      
    return {"ex_equip_rank_up_kind": kinds}

@register_tool("强化ex装", "ex_equip_enhance_up")  
async def ex_equip_enhance_up(botev: BotEvent):  
    await botev.send("请稍等")  
    msg = await botev.message()  
      
    # 解析装备种类参数  
    kinds = []  
    available_kinds = ['粉', '会战金', '普通金', '会战银']  
      
    for kind in available_kinds:  
        if kind in msg:  
            kinds.append(kind)  
            msg.remove(kind)  
      
    # 如果没有指定种类，默认全部  
    if not kinds:  
        kinds = available_kinds  
      
    return {"ex_equip_enhance_up_kind": kinds}
@register_tool("查角色", "search_unit")
async def search_unit(botev: BotEvent):
    await botev.send("请稍等")
    msg = await botev.message()
    unit = None
    unit_name = ""
    try:
        unit_name = msg[0]
        unit = get_id_from_name(unit_name)
        del msg[0]
    except:
        pass

    if unit:
        unit = unit * 100 + 1;
        return {
            "search_unit_id": unit
        }
    else:
        await botev.finish(f"未知昵称{unit_name}")

@register_tool("刷新box", "refresh_box")
async def refresh_box(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("我的支援", "get_my_support")
async def refresh_box(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("查探险编队", "travel_team_view")
async def find_travel_team_view(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("查ex装备", "ex_equip_info")
async def ex_equip_info(botev: BotEvent):
    await botev.send("请稍等")
    ex_equip_info_cb_only = False
    msg = await botev.message()
    try:
        ex_equip_info_cb_only = is_args_exist(msg, '会战')
    except:
        pass
    config = {
        "ex_equip_info_cb_only": ex_equip_info_cb_only
    }
    return config

@register_tool("查兑换角色碎片", "redeem_unit_swap")
async def redeem_unit_swap(botev: BotEvent):
    await botev.send("请稍等")
    really_do = False
    msg = await botev.message()
    try:
        really_do = is_args_exist(msg, '开换')
    except:
        pass
    config = {
        "redeem_unit_swap_do": really_do
    }
    return config

@register_tool("查公会深域进度", "find_clan_talent_quest")
async def find_clan_talent_quest(botev: BotEvent):
    await botev.send("请稍等")
    return {}


@register_tool("兑天井", "gacha_exchange_chara")
async def gacha_exchange_chara(botev: BotEvent):
    await botev.send("请稍等")
    msg = await botev.message()
    gacha_id = ""
    unit_name = ""
    try:
        gacha_id = msg[0]
        del msg[0]
    except:
        pass
    try:
        unit_name = msg[0]
        del msg[0]
    except:
        pass

    current_gacha = {gacha.split(':')[0]: gacha for gacha in db.get_cur_gacha()}

    if gacha_id not in current_gacha:
        await botev.finish(f"未找到该卡池{gacha_id}")

    unit = get_id_from_name(unit_name)
    if not unit:
        await botev.finish(f"未知角色名{unit_name}")

    config = {  
        "gacha_exchange_pool_id": current_gacha[gacha_id],  
        "gacha_exchange_unit_id": unit * 100 + 1
    }
    return config

@sv.on_fullmatch(f"{prefix}半月刊")  
@wrap_hoshino_event  
async def half_schedule_standalone(botev: BotEvent):  
    await botev.send("请稍等")  
    import importlib  
    mod = importlib.import_module('.autopcr.module.modules.nologin', __package__)  
    HalfScheduleModule = mod.half_schedule  
    # 新版 autopcr 把日程源清单从类属性 schedules 换成了静态方法 schedule_sources()，两种写法都兼容
    if hasattr(HalfScheduleModule, 'schedule_sources'):
        schedule_sources = HalfScheduleModule.schedule_sources()
    else:
        schedule_sources = getattr(HalfScheduleModule, 'schedules', None)
    if not schedule_sources:
        await botev.finish("当前 autopcr 版本的 nologin.py 里既没有 schedule_sources() 也没有 schedules，无法生成半月刊")  
  
    def fmt_time(t):  
        return db.parse_time(t).strftime("%Y/%m/%d %H:%M")  
  
    def abbrev_campaign(desc: str) -> str:  
        MAP = {  
            "vh": "VH",  
            "normal": "N",  
            "hard": "H",  
            "normal&hard": "NH",  
            "圣迹": "圣迹",  
            "神殿": "神殿",  
            "探索": "探索",  
        }  
        pattern = r'^(' + '|'.join(re.escape(k) for k in MAP) + r') 掉落\*(\d+(?:\.\d+)?)$'  
        m = re.match(pattern, desc)  
        if m:  
            pfx = MAP[m.group(1)]  
            mult = float(m.group(2))  
            mult_str = str(int(mult)) if mult == int(mult) else str(mult)  
            return f"{pfx}{mult_str}"  
        return desc  
  
    FILTER_KEYWORDS = ["*2.0", "玩家经验", "活动normal", "活动hard", "mana"]  
  
    schedules_data = defaultdict(list)  
    for table, factory in schedule_sources:  
        for row in table.values():  
            schedule = factory(row)  
            if schedule.enabled:  
                desc = schedule.get_description()  
                if any(kw in desc for kw in FILTER_KEYWORDS):  
                    continue  
                desc = abbrev_campaign(desc)  
                if desc.startswith("免费十连"):  
                    desc = "免费十连"  
                key = (fmt_time(schedule.start_time), fmt_time(schedule.end_time))  
                schedules_data[key].append(desc)  
  
    master_coin_pattern = re.compile(r'^.+ 大师币\*(\d+(?:\.\d+)?)$')  
    for key in schedules_data:  
        msgs = schedules_data[key]  
        master_coin_mult = None  
        new_msgs = []  
        for msg in msgs:  
            mc = master_coin_pattern.match(msg)  
            if mc:  
                master_coin_mult = float(mc.group(1))  
            else:  
                new_msgs.append(msg)  
        if master_coin_mult is not None:  
            mult_str = str(int(master_coin_mult)) if master_coin_mult == int(master_coin_mult) else str(master_coin_mult)  
            new_msgs.append(f"大师币{mult_str}")  
        schedules_data[key] = new_msgs  
  
    times = sorted(schedules_data.keys())  
    lines = []  
    mirai = False  
    for time in times:  
        st = time[0]  
        ed = time[1]  
        if not mirai and db.parse_time(st) > datetime.datetime.now():  
            mirai = True  
            lines.append("\n====未来日程====")  
        lines.append(f"{st} - {ed}")  
        for msg in schedules_data[time]:  
            lines.append(f"    {msg}")  
    await send_llonebot_forward(botev, "半月刊", '\n'.join(lines))

# ==================== 查box ====================
# 字段关键词与 autopcr/module/modules/box.py 里 get_box_table 的 multichoice 选项保持一致
BOX_FIELD_GROUPS = [
    ("box_unit_info", "角色信息", ['星级', '等级', '品级', '装备', 'UB', 'S1', 'S2', 'EX', '剧情', '专武1', '专武2', '普碎数', '金碎数']),
    ("box_role_info", "职能信息", ['职能券', '攻击型', '破防型', '增益型', '减益型', '强化型', '治疗型', '坦克型', '干扰型']),
    ("box_talent_info", "属性信息", ['火深域', '水深域', '风深域', '光深域', '暗深域', '火属性', '水属性', '风属性', '光属性', '暗属性', '属性技能', '大师技能']),
    ("box_user_info", "用户信息", ['名字', '钻石', '母猪石', '星球杯', '心碎', 'mana']),
]
# 字段关键词大小写不敏感（ub/ex/s1/s2/mana 等）
BOX_FIELD_LOOKUP = {
    field.upper(): (key, field)
    for key, _, fields in BOX_FIELD_GROUPS
    for field in fields
}
# 注意：第一个参数位置写「所有」会被 wrap_account 当成“全部账号”消费掉（与其它指令一致），
# 所以这里保留 '所有' 只是兼容 `#查box 可可萝 所有` 这种写在后面的情况；全部角色请用 全角色/全部
BOX_ALL_UNIT_KEYWORDS = ('全部', '全角色', '全部角色', '所有角色', '全box', '全BOX', '所有')
BOX_COLUMN_LAYOUT_MAX_UNITS = 10  # 角色不超过该数量时：字段作行、角色作列
BOX_PAGE_ROWS = 25                # 角色较多时：每张图最多显示多少个角色
BOX_IMAGE_MAX_HEIGHT = 12000      # 多账号/多页上下拼接成一张图的最大高度，超过才分页


def _box_usage() -> str:
    lines = [
        f"【查box 用法】{prefix}查box [账号昵称|所有] [角色名...] [全角色/全部] [字段...]",
        f"数据来自缓存（不登录），过期请先发 {prefix}刷新box",
        "",
        "· 账号：不写=默认账号；写 所有=全部账号（与其它指令一致；不写角色时默认查全部角色）；也可写账号昵称",
        "· 角色：可写多个角色名或昵称，如 可可萝 水电",
        "· 全角色/全部：查询全部已解锁角色（数量多时自动分页出图）",
        "· 提示：不写字段会带出「剧情」等超长列，图很大发送慢；只看练度建议写字段，如 星级 等级 品级 专武1",
        "· 字段：可选；写了只显示写出的字段，不写则显示全部（与网页端默认一致）",
        "",
        "可查询字段：",
    ]
    for _, label, fields in BOX_FIELD_GROUPS:
        lines.append(f"  {label}：{' '.join(fields)}")
    lines += [
        "",
        "示例：",
        f"  {prefix}查box 可可萝",
        f"  {prefix}查box 可可萝 凯露 星级 等级 专武1",
        f"  {prefix}查box 所有                        （全部账号的全部角色，图会很多）",
        f"  {prefix}查box 全角色 星级 等级 专武1       （当前账号的全部角色）",
        f"  {prefix}查box 所有 可可萝 星级 等级        （全部账号查可可萝）",
        f"  {prefix}查box 所有 全角色 星级 等级        （全部账号×全部角色，图会很多）",
        f"  {prefix}查box 可可萝 钻石 母猪石           （只查账号资源）",
        f"  {prefix}导出查box 所有 可可萝 星级 等级    （导出为 Excel）",
    ]
    return "\n".join(lines)


def _fmt_box_value(v) -> str:
    if v is None or v == '':
        return '-'
    # 「剧情」这类字段是每行一个羁绊角色的多行文本；一行被撑成好几行高后，
    # 几十个角色拼出来的图会暴涨到千万像素、单张几 MB，发送极慢，这里压成单行
    s = str(v)
    if '\n' in s or '\r' in s:
        s = '、'.join(x.strip() for x in s.splitlines() if x.strip()) or '-'
    return s


def _parse_box_record(header, record: Dict):
    """把一行数据拆成账号信息与角色练度

    返回 (user_fields, user_values, unit_names, unit_fields, unit_values)
      user_fields: 普通表头（昵称/状态/数据时间/钻石/深域...）
      user_values: {字段: 值}
      unit_names:  角色名列表（嵌套表头 dict 的 key）
      unit_fields: 角色字段并集（保持出现顺序）
      unit_values: {角色名: {字段: 值}}
    """
    user_fields = []
    user_values = {}
    unit_names = []
    unit_fields = []
    unit_values = {}
    for h in header:
        if isinstance(h, dict):
            for unit_name, fields in h.items():
                fields = [str(f) for f in (fields or []) if f]
                name = str(unit_name)
                if not fields or name in unit_values:
                    continue
                vals = record.get(unit_name)
                if not isinstance(vals, dict):
                    vals = {}
                unit_names.append(name)
                unit_values[name] = vals
                for f in fields:
                    if f not in unit_fields:
                        unit_fields.append(f)
        else:
            key = str(h)
            user_fields.append(key)
            user_values[key] = record.get(h, '')
    return user_fields, user_values, unit_names, unit_fields, unit_values


def _pack_box_images(images: List[Image.Image], bg: str,
                     max_height: int = BOX_IMAGE_MAX_HEIGHT, gap: int = 16) -> List[Image.Image]:
    """把多张图上下拼成一张长图；超过 max_height 才分页"""
    if not images:
        return []
    groups: List[List[Image.Image]] = []
    cur: List[Image.Image] = []
    cur_h = 0
    for img in images:
        add_h = img.height + (gap if cur else 0)
        if cur and cur_h + add_h > max_height:
            groups.append(cur)
            cur, cur_h = [], 0
            add_h = img.height
        cur.append(img)
        cur_h += add_h
    if cur:
        groups.append(cur)

    out: List[Image.Image] = []
    for group in groups:
        w = max(i.width for i in group)
        h = sum(i.height for i in group) + gap * (len(group) - 1)
        canvas = Image.new('RGB', (w, h), bg)
        y = 0
        for i, img in enumerate(group):
            if i:
                y += gap
            canvas.paste(img, (0, y))
            y += img.height
        out.append(canvas)
    return out


_BOX_FONT_CACHE = {}


def _box_font(size: int):
    """按字号取字体（带缓存）；全角色大表用 22 号字，图小很多、发送快"""
    f = _BOX_FONT_CACHE.get(size)
    if f is None:
        try:
            from PIL import ImageFont
            f = ImageFont.truetype(drawer.font_path, size=size)
        except Exception:
            f = drawer.font
        _BOX_FONT_CACHE[size] = f
    return f


def _build_box_images(resp) -> List[Image.Image]:
    """把 get_box_table 的嵌套表头结果渲染成图片；没有表格数据时返回 []。

    模块返回的 table 结构（单账号一行；「所有」全部账号时每个账号一行，并多出 昵称/状态 两列）：
      header = ["数据时间", "钻石", ..., {"可可萝": ["星级", "等级", ...]}, {"凯露": [...]}, ...]
      data   = [{"数据时间": ..., "钻石": ..., "可可萝": {"星级": ..., ...}, "凯露": {...}}, ...]
    通用 draw_task_result 不支持这种嵌套表头，所以这里单独渲染。

    多个账号会合并进同一张表格：字段作行，列名是「账号-角色」（单账号时就是角色名），
    账号信息（昵称/状态/数据时间/钻石...）作为最上面几行；列数太多（如全角色）才改成
    每个账号一段“角色 × 字段”竖表并上下拼成一张长图。
    """
    table = getattr(resp, 'table', None)
    if not table or not table.header or not table.data:
        return []
    colors = drawer.color()
    font = drawer.font
    bg = colors.get('bg', 'white')

    parsed = []
    for record in table.data:
        if not isinstance(record, dict):
            continue
        p = _parse_box_record(table.header, record)
        if p[0] or p[2]:
            parsed.append(p)
    if not parsed:
        return []

    multi = len(parsed) > 1

    # 1) 没选任何角色字段（只查账号资源）：一张“账号 × 字段”表
    if not any(p[3] for p in parsed):
        user_fields = []
        for p in parsed:
            for f in p[0]:
                if f not in user_fields:
                    user_fields.append(f)
        rows = [[_fmt_box_value(p[1].get(f, '')) for f in user_fields] for p in parsed]
        return [draw_table(rows, user_fields, font=font, colors=colors)]

    # 2) 角色列：每个账号的每个角色一列，列名 = 账号-角色（单账号时就是角色名）
    columns = []  # [(列名, 账号信息dict, 角色值dict)]
    for p in parsed:
        user_fields, user_values, unit_names, unit_fields, unit_values = p
        acc = str(user_values.get('昵称', '')).strip() if multi else ''
        for name in unit_names:
            label = f"{acc}-{name}" if acc else name
            columns.append((label, user_values, unit_values[name]))

    unit_fields_all = []
    user_fields_all = []
    for p in parsed:
        for f in p[0]:
            if f not in user_fields_all:
                user_fields_all.append(f)
        for f in p[3]:
            if f not in unit_fields_all:
                unit_fields_all.append(f)

    # 2a) 列数不多：所有账号合并成一张表（账号信息行 + 角色字段行，列=账号-角色）
    if len(columns) <= BOX_COLUMN_LAYOUT_MAX_UNITS:
        header_row = ["字段"] + [label for label, _, _ in columns]
        rows = []
        for f in user_fields_all:
            rows.append([f] + [_fmt_box_value(uv.get(f, '')) for _, uv, _ in columns])
        for f in unit_fields_all:
            rows.append([f] + [_fmt_box_value(vals.get(f, '')) for _, _, vals in columns])
        return [draw_table(rows, header_row, font=font, colors=colors)]

    # 2b) 列数太多（例如“全角色”）：每个账号一段“角色 × 字段”竖表，上下拼成一张长图
    #     角色很多时换 22 号字，整张图面积小 1/3 左右，编码/上传都快不少
    page_font = _box_font(22) if len(columns) > 40 else font
    images: List[Image.Image] = []
    for p in parsed:
        user_fields, user_values, unit_names, unit_fields, unit_values = p
        info_rows = [[f, _fmt_box_value(user_values.get(f, ''))] for f in user_fields]
        if info_rows:
            images.append(draw_table(info_rows, ["项目", "内容"], font=font, colors=colors))
        units = [(n, unit_values[n]) for n in unit_names]
        for start in range(0, len(units), BOX_PAGE_ROWS):
            chunk = units[start:start + BOX_PAGE_ROWS]
            header_row = ["角色"] + unit_fields
            rows = [[name] + [_fmt_box_value(vals.get(f, '')) for f in unit_fields] for name, vals in chunk]
            images.append(draw_table(rows, header_row, font=page_font, colors=colors))
    return _pack_box_images(images, bg)


@register_tool("查box", "get_box_table")
async def get_box_table(botev: BotEvent):
    msg = await botev.message()
    # 先把参数拷出来再清空：msg 就是事件里的那个 list，
    # 不清空的话后面的 check_final_args_be_empty 会报“未知的参数”
    tokens = list(msg)
    msg.clear()
    all_accounts = bool(getattr(botev, '_box_all_accounts', False))

    if any(t in ('帮助', '用法', '?', '？') for t in tokens):
        await botev.finish(_box_usage())

    box_all_unit = False
    selected = {key: [] for key, _, _ in BOX_FIELD_GROUPS}
    use_field_filter = False
    known_units = []
    unknown_units = []
    seen_units = set()

    for token in tokens:
        if token in BOX_ALL_UNIT_KEYWORDS:
            box_all_unit = True
            continue
        field = BOX_FIELD_LOOKUP.get(token.upper())
        if field:
            key, canonical = field
            use_field_filter = True
            if canonical not in selected[key]:
                selected[key].append(canonical)
            continue
        unit = get_id_from_name(token)
        if unit:
            unit_id = unit * 100 + 1
            if unit_id not in seen_units:
                seen_units.add(unit_id)
                known_units.append(unit_id)
        else:
            unknown_units.append(token)

    if unknown_units:
        await botev.finish(
            "无法识别：" + "、".join(unknown_units) +
            f"\n（既不是角色名，也不是可查询字段；发送 {prefix}查box 帮助 查看用法）")

    if all_accounts and not known_units:
        # 「所有」= 全部账号；没指定角色时默认查全部角色
        box_all_unit = True

    if not known_units and not box_all_unit:
        await botev.finish(_box_usage())

    if box_all_unit:
        # 已经包含全部角色，再点名角色只会让模块把同一个角色输出两遍
        known_units = []

    await botev.send("请稍等")

    config = {
        'box_unit': known_units,
        'box_all_unit': box_all_unit,
    }
    if use_field_filter:
        # 只传选中的字段；没选中的类别传空列表，模块就不会再塞默认的全部字段
        config.update(selected)
    return config

@register_tool("免费十连", "free_gacha")
async def free_gacha(botev: BotEvent):
    await botev.send("请稍等")
    msg = await botev.message()
    gacha_id_input = 0  
    try:  
        gacha_id_input = int(msg[0])  
        del msg[0]  
    except:  
        pass  
      
    # 匹配带名字的候选项  
    candidates = db.free_gacha_ids_candidate()  
    matched = [c for c in candidates if int(str(c).split(':')[0]) == gacha_id_input]  
    gacha_id = matched[0] if matched else str(gacha_id_input)  
      
    config = {  
        "free_gacha_select_ids": [gacha_id],  
        "today_end_gacha_no_do": False,  
    }
    return config

# @register_tool("智能刷n图", "smart_normal_sweep")
# async def smart_normal_swee(botev: BotEvent):
    # await botev.send("请稍等")
    # msg = await botev.message()
    # config = {
        # "normal_sweep_strategy": "刷最缺",
        # "normal_sweep_quest_scope": "全部",
        # "normal_sweep_consider_unit": "所有",
        # "normal_sweep_consider_unit_fav": True,
        # "normal_sweep_equip_ok_to_full": True
    # }
    
    # try:
        # if is_args_exist(msg, '新开图'):
            # normal_sweep_quest_scope = '新开图'
        # elif is_args_exist(msg, '可扫荡'):
            # normal_sweep_quest_scope = '可扫荡'
    # except:
        # pass
    # config = {
        # "normal_sweep_quest_scope": normal_sweep_quest_scope,
        # "normal_sweep_consider_unit_fav": True,
        # "normal_sweep_equip_ok_to_full": True,
    # }
    # return config
    
@register_tool("智能刷h图", "smart_hard_sweep")
async def smart_hard_sweep(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("领取礼物箱", "present_receive")
async def present_receive(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("智能刷外传", "smart_shiori_sweep")
async def smart_shiori_sweep(botev: BotEvent):
    await botev.send("请稍等")
    return {}  

@register_tool("刷专二", "mirai_very_hard_sweep")
async def mirai_very_hard_sweep(botev: BotEvent):
    await botev.send("请稍等")
    return {}    

@register_tool("领小屋体力", "room_accept_all")
async def room_accept_all(botev: BotEvent):
    await botev.send("请稍等")
    return {}  

@register_tool("公会点赞", "clan_like")
async def clan_like(botev: BotEvent):
    await botev.send("请稍等")
    return {}  

@register_tool("领每日体力", "mission_receive_first")
async def mission_receive_first(botev: BotEvent):
    await botev.send("请稍等")
    return {}  

@register_tool("收菜", "travel_quest_sweep")
async def travel_quest_sweep(botev: BotEvent):
    await botev.send("请稍等")
    return {}

@register_tool("查深域", "find_talent_quest")
async def find_talent_quest(botev: BotEvent):
    await botev.send("请稍等")
    return {}
    
@register_tool("查刀数", "clan_battle_knive")
async def clan_battle_knive(botev: BotEvent):
    await botev.send("请稍等")
    return {}
    

@register_tool("拉角色练度", "unit_promote")
async def unit_promote(botev: BotEvent):  
    await botev.send("请稍等")  
    msg = await botev.message()  
  
    config = {  
        "unit_promote_level_when_fail_to_equip_or_skill": False,  
        "unit_promote_rank_when_fail_to_unique_equip": False,  
        "unit_promote_rank_use_raw_ore": False,  
        "unit_promote_buy_memory_when_fail_to_unique_equip": False,  
        "unit_promote_unique2_when_fail_to_unique_equip2": False,  
        "unit_promote_to_max_level": False,  
        "unit_promote_all_to_max": False,  
        "unit_promote_level": 1,  
        "unit_promote_rank": 1,  
        "unit_promote_skill_ub": 1,  
        "unit_promote_skill_s1": 1,  
        "unit_promote_skill_s2": 1,  
        "unit_promote_skill_ex": 1,  
        "unit_promote_unique_equip1_level": 0,  
        "unit_promote_unique_equip2_level": 5,  
        "unit_promote_equip_0": -1,  
        "unit_promote_equip_1": -1,  
        "unit_promote_equip_2": -1,  
        "unit_promote_equip_3": -1,  
        "unit_promote_equip_4": -1,  
        "unit_promote_equip_5": -1,  
        "unit_promote_units": []  
    }  
  
    # 先解析布尔关键词参数（会从msg中移除匹配项）  
    config["unit_promote_level_when_fail_to_equip_or_skill"] = is_args_exist(msg, '自动拉等级')  
    config["unit_promote_rank_when_fail_to_unique_equip"] = is_args_exist(msg, '自动拉品级')  
    config["unit_promote_rank_use_raw_ore"] = is_args_exist(msg, '使用原矿')  
    config["unit_promote_buy_memory_when_fail_to_unique_equip"] = is_args_exist(msg, '自动购买记忆碎片')  
    config["unit_promote_unique2_when_fail_to_unique_equip2"] = is_args_exist(msg, '自动专武1')  
    config["unit_promote_to_max_level"] = is_args_exist(msg, '等级升至上限')  
    config["unit_promote_all_to_max"] = is_args_exist(msg, '一键升至上限')  
  
    # 按顺序解析数值参数：等级 品级 ub s1 s2 ex  
    try:  
        config["unit_promote_level"] = int(msg[0])  
        del msg[0]  
    except:  
        pass  
    try:  
        config["unit_promote_rank"] = int(msg[0])  
        del msg[0]  
    except:  
        pass  
    try:  
        config["unit_promote_skill_ub"] = int(msg[0])  
        del msg[0]  
    except:  
        pass  
    try:  
        config["unit_promote_skill_s1"] = int(msg[0])  
        del msg[0]  
    except:  
        pass  
    try:  
        config["unit_promote_skill_s2"] = int(msg[0])  
        del msg[0]  
    except:  
        pass  
    try:  
        config["unit_promote_skill_ex"] = int(msg[0])  
        del msg[0]  
    except:  
        pass  
  
    # 解析6个装备星级（左上到右下）  
    equip_slots = ["unit_promote_equip_0", "unit_promote_equip_1",  
                   "unit_promote_equip_2", "unit_promote_equip_3",  
                   "unit_promote_equip_4", "unit_promote_equip_5"]  
    for slot in equip_slots:  
        try:  
            val = int(msg[0])  
            if val in [-1, 0, 1, 2, 3, 4, 5]:  
                config[slot] = val  
            del msg[0]  
        except:  
            pass  
  
    # 专武1等级  
    try:  
        config["unit_promote_unique_equip1_level"] = int(msg[0])  
        del msg[0]  
    except:  
        pass  
  
    # 专武2等级  
    try:  
        config["unit_promote_unique_equip2_level"] = int(msg[0])  
        del msg[0]  
    except:  
        pass  
  
    # 角色列表  
    unknown_units = []  
    while msg:  
        try:  
            unit_name = msg[0]  
            unit = get_id_from_name(unit_name)  
            if unit:  
                config["unit_promote_units"].append(unit * 100 + 1)  
            else:  
                unknown_units.append(unit_name)  
            del msg[0]  
        except:  
            break  
  
    # 错误处理  
    if unknown_units:  
        await botev.finish(f"未知昵称{', '.join(unknown_units)}")  
    if not config["unit_promote_units"]:  
        config["unit_promote_units"] = list(range(100101, 199901, 100))  
  
    return config

@register_tool("大富翁", "caravan_play")
async def caravan_play(botev: BotEvent):
    await botev.send("请稍等，搬空商店将自动保留X个骰子")
    return {}


@register_tool("商店购买", "caravan_shop_buy")
async def caravan_shop_buy(botev: BotEvent):
    msg = await botev.message()
    # 发送任务正在进行提示
    await botev.send("购买中，请稍等")
    # 默认配置：购买当期商店
    config = {
        "caravan_shop_last_season": False
    }
    
    try:
        # 解析购买上期/当期商店（直接提取关键词）
        if is_args_exist(msg, "上期"):
            config["caravan_shop_last_season"] = True
        elif is_args_exist(msg, "当期"):
            config["caravan_shop_last_season"] = False
    except Exception as e:
        logger.warning(f"解析大富翁商店购买参数出错: {e}")
    
    # 检查未识别参数
    if msg:
        await botev.finish(f"未知的参数：【{' '.join(msg)}】")
    
    return config

@register_tool("炼金", "ex_equip_rainbow_enchance")      
async def ex_equip_rainbow_enchance_tool(botev: BotEvent):      
    await botev.send("请稍等")      
    msg = await botev.message()  
      
    # 先解析操作类型关键词(会从msg中移除)  
    operation = "看属性"      
    if is_args_exist(msg, '炼成'):      
        operation = "炼成"      
    elif is_args_exist(msg, '看概率'):      
        operation = "看概率"  
      
    # Create reverse mapping    
    ch2index = {v: k for k, v in UnitAttribute.index2ch.items()}    
    ch2index["任意"] = 0    
        
    # Parse 4 attribute parameters    
    attributes = []    
    for i in range(4):    
        try:    
            attr_name = msg[0]    
            del msg[0]    
            if attr_name in ch2index:    
                attributes.append(ch2index[attr_name])    
            else:    
                await botev.finish(f"未知属性名: {attr_name}")    
        except:    
            await botev.finish(f"请输入第{i+1}个属性参数")    
        
    # Parse target sum integer    
    target_sum = 0    
    try:    
        target_sum = int(msg[0])    
        del msg[0]    
    except:    
        pass  # Optional parameter    
      
    # Parse 彩装ID (保持为字符串!)  
    equip_id = ""  
    try:    
        equip_id = msg[0]  # 不要用 int(),保持字符串  
        del msg[0]    
    except:    
        pass  
          
    config = {    
        "ex_equip_rainbow_enchance_sub_status_1": attributes[0],    
        "ex_equip_rainbow_enchance_sub_status_2": attributes[1],    
        "ex_equip_rainbow_enchance_sub_status_3": attributes[2],    
        "ex_equip_rainbow_enchance_sub_status_4": attributes[3],    
        "ex_equip_rainbow_enchance_target_sum": target_sum,    
        "ex_equip_rainbow_enchance_id": equip_id,  # 字符串形式  
        "ex_equip_rainbow_enchance_action": operation      
    }      
    return config
  
@register_tool("撤下会战ex装", "remove_cb_ex_equip")
async def remove_cb_ex_equip(botev: BotEvent):
    await botev.send("请稍等")
    return {}
  
@register_tool("撤下普通ex装", "remove_normal_ex_equip")
async def remove_normal_ex_equip(botev: BotEvent):
    await botev.send("请稍等")
    return {}  

@register_tool("买记忆碎片", "unit_memory_buy")  
async def buy_unit_memory(botev: BotEvent):  
    msg = await botev.message()  
    await botev.send("请稍等")  
  
    # 解析角色名  
    unit_name = ""  
    unit_id = None  
    try:  
        unit_name = msg[0]  
        unit_id = get_id_from_name(unit_name)  
        del msg[0]  
    except:  
        pass  
  
    if not unit_id:  
        await botev.finish(f"未知昵称{unit_name}，请指定角色")  
  
    unit_id = unit_id * 100 + 1  
  
    # 解析星级（默认6）  
    star = 6  
    try:  
        star = int(msg[0])  
        del msg[0]  
    except:  
        pass  
  
    # 解析专武等级（默认0）  
    unique_level = 0  
    try:  
        unique_level = int(msg[0])  
        del msg[0]  
    except:  
        pass  
  
    # 解析开关参数  
    do_buy = is_args_exist(msg, '开买')  
    exceed_state = is_args_exist(msg, '界限突破')  
  
    config = {  
        "unit_memory_buy_unit": unit_id,  
        "unit_memory_unit_star": star,  
        "unit_memory_unique_equip_level": unique_level,  
        "unit_memory_unit_exceed_state": exceed_state,  
        "unit_memory_do_buy": do_buy,  
    }  
    return config
    
@register_tool("角色升星", "unit_evolution")  
async def unit_evolution_tool(botev: BotEvent):  
    await botev.send("请稍等")  
    msg = await botev.message()  
  
    # 解析目标星级（默认5）  
    target_rarity = 5  
    try:  
        val = int(msg[0])  
        if val in range(2, 6):  
            target_rarity = val  
            del msg[0]  
    except:  
        pass  
  
    # 解析开关参数  
    to_max_rarity = is_args_exist(msg, '升至最高')  
    ignore_memory = is_args_exist(msg, '忽略盈余')  
  
    # 解析角色列表  
    units = []  
    unknown_units = []  
    while msg:  
        unit_name = msg[0]  
        unit = get_id_from_name(unit_name)  
        if unit:  
            units.append(unit * 100 + 1)  
        else:  
            unknown_units.append(unit_name)  
        del msg[0]  
  
    if unknown_units:  
        await botev.finish(f"未知昵称{', '.join(unknown_units)}")  
  
    if not units:  
        await botev.finish("请指定角色")  
  
    return {  
        "unit_evolution_units": units,  
        "unit_evolution_to_rarity": target_rarity,  
        "unit_evolution_to_max_rarity": to_max_rarity,  
        "unit_evolution_ignore_memory": ignore_memory,  
    }   

@register_tool("角色突破", "unit_exceed")  
async def unit_exceed_tool(botev: BotEvent):  
    await botev.send("请稍等")  
    msg = await botev.message()  
  
    # 解析保留Mana下限（亿），默认10  
    mana_keep = 10  
    try:  
        val = int(msg[0])  
        mana_keep = val  
        del msg[0]  
    except:  
        pass  
  
    # 解析开关参数  
    ignore_memory = is_args_exist(msg, '忽略盈余')  
  
    # 解析角色列表  
    units = []  
    unknown_units = []  
    while msg:  
        unit_name = msg[0]  
        unit = get_id_from_name(unit_name)  
        if unit:  
            units.append(unit * 100 + 1)  
        else:  
            unknown_units.append(unit_name)  
        del msg[0]  
  
    if unknown_units:  
        await botev.finish(f"未知昵称{', '.join(unknown_units)}")  
  
    if not units:  
        await botev.finish("请指定角色")  
  
    return {  
        "unit_exceed_units": units,  
        "unit_exceed_ignore_memory": ignore_memory,  
        "unit_exceed_mana_keep": mana_keep,  
    }   
    


@register_tool("挂会战支援", "set_cb_support")    
async def set_cb_support(botev: BotEvent):    
    msg = await botev.message()    
    await botev.send("请稍等")    
  
    units = []    
    stars = []    
    unknown_units = []    
    for _ in range(2):    
        try:    
            unit_name = msg[0]    
            unit = get_id_from_name(unit_name)    
            if unit:    
                units.append(unit * 100 + 1)    
                stars.append(0)    
            else:    
                if unit_name[0].isdigit():    
                    star = int(unit_name[0])    
                    unit = get_id_from_name(unit_name[1:])    
                    if unit:    
                        units.append(unit * 100 + 1)    
                        stars.append(star)    
                    else:    
                        unknown_units.append(unit_name)    
                else:    
                    unknown_units.append(unit_name)    
            del msg[0]    
        except:    
            break    
  
    if unknown_units:    
        await botev.finish(f"未知昵称{', '.join(unknown_units)}")    
  
    if not units:    
        await botev.finish("请指定至少一个角色，如：#挂会战支援 角色1 角色2")    
  
    config = {    
        "set_cb_support_unit_id_1": units[0],    
        "set_cb_support_unit_id_2": units[1] if len(units) > 1 else units[0],    
        "set_cb_support_star_1": stars[0],    
        "set_cb_support_star_2": stars[1] if len(stars) > 1 else stars[0],    
    }    
    return config


  
@register_tool("挂地下城支援", "set_dungeon_support")    
async def set_dungeon_support(botev: BotEvent):    
    msg = await botev.message()    
    await botev.send("请稍等")    
  
    units = []    
    stars = []    
    unknown_units = []    
    for _ in range(2):    
        try:    
            unit_name = msg[0]    
            unit = get_id_from_name(unit_name)    
            if unit:    
                units.append(unit * 100 + 1)    
                stars.append(0)  # 0 means no change  
            else:    
                if unit_name[0].isdigit():    
                    star = int(unit_name[0])    
                    unit = get_id_from_name(unit_name[1:])    
                    if unit:    
                        units.append(unit * 100 + 1)    
                        stars.append(star)    
                    else:    
                        unknown_units.append(unit_name)    
                else:    
                    unknown_units.append(unit_name)    
            del msg[0]    
        except:    
            break    
  
    if unknown_units:    
        await botev.finish(f"未知昵称{', '.join(unknown_units)}")    
  
    if not units:    
        await botev.finish("请指定至少一个角色，如：#挂地下城支援 角色1 角色2")    
  
    config = {    
        "set_dungeon_support_unit_id_1": units[0],    
        "set_dungeon_support_unit_id_2": units[1] if len(units) > 1 else units[0],    
        "set_dungeon_support_star_1": stars[0],    
        "set_dungeon_support_star_2": stars[1] if len(stars) > 1 else stars[0],    
    }    
    return config
  
  
@register_tool("挂好友支援", "set_friend_support")    
async def set_friend_support(botev: BotEvent):    
    msg = await botev.message()    
    await botev.send("请稍等")    
  
    units = []    
    stars = []    
    unknown_units = []    
    for _ in range(2):    
        try:    
            unit_name = msg[0]    
            unit = get_id_from_name(unit_name)    
            if unit:    
                units.append(unit * 100 + 1)    
                stars.append(0)    
            else:    
                if unit_name[0].isdigit():    
                    star = int(unit_name[0])    
                    unit = get_id_from_name(unit_name[1:])    
                    if unit:    
                        units.append(unit * 100 + 1)    
                        stars.append(star)    
                    else:    
                        unknown_units.append(unit_name)    
                else:    
                    unknown_units.append(unit_name)    
            del msg[0]    
        except:    
            break    
  
    if unknown_units:    
        await botev.finish(f"未知昵称{', '.join(unknown_units)}")    
  
    if not units:    
        await botev.finish("请指定至少一个角色，如：#挂好友支援 角色1 角色2")    
  
    config = {    
        "set_friend_support_unit_id_1": units[0],    
        "set_friend_support_unit_id_2": units[1] if len(units) > 1 else units[0],    
        "set_friend_support_star_1": stars[0],    
        "set_friend_support_star_2": stars[1] if len(stars) > 1 else stars[0],    
    }    
    return config


@register_tool("一键穿ex", "one_click_ex_equip")  
async def one_click_ex_equip_tool(botev: BotEvent):  
    await botev.send("请稍等")  
    msg = await botev.message()  
  
    unit_name = ""  
    unit_id = None  
    try:  
        unit_name = msg[0]  
        unit_id = get_id_from_name(unit_name)  
        del msg[0]  
    except:  
        pass  
  
    if not unit_id:  
        await botev.finish(f"未知角色名{unit_name}")  
  
    unit_id = unit_id * 100 + 1  
  
    # Parse selection: "试穿" or 3 space-separated numbers  
    selection = "试穿"  
    if msg:  
        if msg[0] == '试穿':  
            del msg[0]  
        else:  
            # Collect 3 numbers from msg  
            parts = []  
            for _ in range(3):  
                try:  
                    parts.append(msg[0])  
                    del msg[0]  
                except:  
                    break  
            if len(parts) == 3:  
                selection = ' '.join(parts)  
            else:  
                await botev.finish(f"请输入3个数字(如 1 1 2)或'试穿'")  
  
    return {  
        "one_click_ex_unit_id": unit_id,  
        "one_click_ex_selection": selection,  
    }
    
@register_tool("查ID", "search_ex_equip_id")  
async def search_ex_equip_id(botev: BotEvent):  
    await botev.send("请稍等")  
    msg = await botev.message()  
    equip_name = ""  
    try:  
        equip_name = msg[0]  
        del msg[0]  
    except:  
        await botev.finish("请输入装备名称")  
    return {  
        "search_ex_equip_name": equip_name,  
    }
  
@register_tool("添加好友", "add_friend")  
async def add_friend_tool(botev: BotEvent):  
    msg = await botev.message()  
    await botev.send("请稍等")  
      
    viewer_id = ""  
    try:  
        viewer_id = msg[0]  
        del msg[0]  
    except:  
        pass  
      
    if not viewer_id:  
        await botev.finish("请输入玩家UID，如：#添加好友 123456789")  
      
    if not viewer_id.isdigit():  
        await botev.finish(f"玩家UID必须是数字: {viewer_id}")  
      
    config = {  
        "add_friend_viewer_id": viewer_id,  
    }  
    return config  
    
@sv.on_prefix(f"{prefix}日常设置")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account  
async def daily_set_config(botev: BotEvent, acc: Account):  
    alias = escape(acc.alias)  
    msg = await botev.message()  
  
    if not msg:  
        await botev.finish(  
            f"格式：\n"  
            f"  {prefix}日常设置 模块序号          查看选项\n"  
            f"  {prefix}日常设置 模块序号 选项序号      查看可选值\n"  
            f"  {prefix}日常设置 模块序号 选项序号 值    设置\n"  
            f"发送 {prefix}日常面板 查看模块序号"  
        )  
  
    indexed_modules = _get_daily_modules(acc)  
  
    # ---- 匹配模块 ----  
    module_target = msg[0]  
    success, failed = _match_modules([module_target], indexed_modules)  
    if failed:  
        await botev.finish(f"模块匹配失败: {failed[0]}")  
    mod_idx, target_module = success[0]  
  
    config_items = list(target_module.config.items())  # [(key, Config), ...]  
  
    # ---- 只传模块：显示选项列表 ----  
    if len(msg) == 1:  
        if not config_items:  
            await botev.finish(  
                f"【{target_module.name}】没有子选项，仅支持开关\n"  
                f"使用 {prefix}日常开启/{prefix}日常关闭 {mod_idx}"  
            )  
  
        enabled = acc.data.config.get(target_module.key, target_module.default)  
        header = ["序号", "选项", "当前值", "类型"]  
        content = []  
        for oidx, (key, cfg) in enumerate(config_items, 1):  
            try:  
                display = target_module.get_config_display(key)  
                type_label = {  
                    'bool': '布尔', 'int': '整数', 'single': '单选',  
                    'multi': '多选', 'multi_search': '多选搜索',  
                    'text': '文本', 'time': '时间',  
                }.get(cfg.config_type, cfg.config_type)  
                content.append([str(oidx), cfg.desc, display, type_label])  
            except Exception:  
                content.append([str(oidx), cfg.desc, "?", "?"])  
  
        img = await drawer.draw(header, content)  
        status = "开启" if enabled else "关闭"  
        await botev.send(  
            f"【{alias}】{mod_idx}.{target_module.name} (当前:{status})\n"  
            f"查看可选值: {prefix}日常设置 {mod_idx} 选项序号\n"  
            f"直接设置: {prefix}日常设置 {mod_idx} 选项序号 值\n"  
            + outp_b64(img)  
        )  
        return  
  
    # ---- 匹配选项 ----  
    option_target = msg[1]  
    target_config = None  
    option_idx = None  
  
    if option_target.isdigit():  
        oidx = int(option_target)  
        if 1 <= oidx <= len(config_items):  
            option_idx = oidx  
            target_config = config_items[oidx - 1][1]  
  
    if not target_config:  
        for oidx, (key, cfg) in enumerate(config_items, 1):  
            if cfg.desc == option_target or key == option_target:  
                option_idx = oidx  
                target_config = cfg  
                break  
  
    if not target_config:  
        options = ', '.join(f"{i}.{cfg.desc}" for i, (_, cfg) in enumerate(config_items, 1))  
        await botev.finish(f"未找到选项【{option_target}】\n可用: {options}")  
  
    ctype = target_config.config_type  
    current_display = target_module.get_config_display(target_config.key)  
  
    # ---- 只传模块+选项：显示候选值 ----  
    if len(msg) == 2:  
        try:  
            candidates = target_config.candidates  
        except Exception:  
            candidates = []  
  
        if ctype == 'text':  
            await botev.finish(  
                f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
                f"当前: {current_display}\n"  
                f"类型: 文本，直接输入内容\n"  
                f"设置: {prefix}日常设置 {mod_idx} {option_idx} 你的文本"  
            )  
        elif ctype == 'time':  
            await botev.finish(  
                f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
                f"当前: {current_display}\n"  
                f"类型: 时间，格式 HH:MM\n"  
                f"设置: {prefix}日常设置 {mod_idx} {option_idx} 05:30"  
            )  
        elif ctype == 'bool':  
            await botev.finish(  
                f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
                f"当前: {current_display}\n"  
                f"可选: 开启 / 关闭\n"  
                f"设置: {prefix}日常设置 {mod_idx} {option_idx} 开启"  
            )  
  
        if not candidates:  
            await botev.finish(  
                f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
                f"当前: {current_display}\n"  
                f"无预设候选值，直接输入值"  
            )  
  
        # 构建候选值表格  
        header = ["候选值", ""]  
        content = []  
        current_value = target_config.get_value()  
        for c in candidates:  
            display = str(target_config.candidate_display(c))  
            if ctype in ('multi', 'multi_search'):  
                selected = "#成功" if (isinstance(current_value, list) and c in current_value) else ""  
            else:  
                selected = "#成功" if c == current_value else ""  
            content.append([display, selected])  
  
        if len(content) > 50:  
            content = content[:50]  
            content.append([f"共{len(candidates)}项，建议去网页配置", ""])  
  
        img = await drawer.draw(header, content)  
  
        # 根据类型给出输入提示  
        if ctype in ('multi', 'multi_search'):  
            hint = f"多选用逗号分隔，如: {prefix}日常设置 {mod_idx} {option_idx} {str(target_config.candidate_display(candidates[0]))}"  
            if len(candidates) > 1:  
                hint += f",{str(target_config.candidate_display(candidates[1]))}"  
        elif ctype == 'int':  
            hint = f"直接输入数字，如: {prefix}日常设置 {mod_idx} {option_idx} {candidates[0]}"  
        else:  
            hint = f"输入候选值，如: {prefix}日常设置 {mod_idx} {option_idx} {str(target_config.candidate_display(candidates[0]))}"  
  
        await botev.send(  
            f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
            f"当前: {current_display}\n"  
            f"{hint}\n"  
            + outp_b64(img)  
        )  
        return  
  
    # ---- 设置值 ----  
    value_str = ' '.join(msg[2:])  
  
    # 特殊关键词：清空  
    if value_str in ('清空', '空', 'clear', 'none', '无'):  
        if ctype == 'multi' or ctype == 'multi_search':  
            final_value = []  
        elif ctype == 'text':  
            final_value = ""  
        elif ctype == 'bool':  
            final_value = False  
        elif ctype in ('int', 'single'):  
            # int/single 通常不能为空，恢复默认值  
            final_value = target_config.default  
        elif ctype == 'time':  
            final_value = target_config.default  
        else:  
            final_value = target_config.default  
  
        acc.data.config[target_config.key] = final_value  
  
        if isinstance(final_value, list):  
            display_val = '(空)' if not final_value else ', '.join(  
                str(target_config.candidate_display(v)) for v in final_value  
            )  
        else:  
            display_val = str(target_config.candidate_display(final_value)) if final_value is not None else '(空)'  
  
        await botev.send(  
            f"【{alias}】{target_module.name}\n"  
            f"{target_config.desc}: {display_val}"  
        )  
        return  
  
    try:  
        candidates = target_config.candidates  
    except Exception:  
        candidates = []  
  
    final_value = None  
  
    if ctype == 'text':  
        final_value = value_str  
  
    elif ctype == 'time':  
        parts = value_str.replace('：', ':').split(':')  
        if len(parts) != 2:  
            parts = value_str.split()  
        if len(parts) != 2:  
            await botev.finish("时间格式错误，请输入 HH:MM，如 05:30")  
        try:  
            h, m = int(parts[0]), int(parts[1])  
            if not (0 <= h < 24 and 0 <= m < 60):  
                await botev.finish("时间范围错误，小时0-23，分钟0-59")  
        except ValueError:  
            await botev.finish("时间格式错误，请输入数字 HH:MM")  
        final_value = parts  
  
    elif ctype == 'bool':  
        true_vals = {'开启', '开', 'true', '是', '1', 'on'}  
        false_vals = {'关闭', '关', 'false', '否', '0', 'off'}  
        if value_str.lower() in true_vals:  
            final_value = True  
        elif value_str.lower() in false_vals:  
            final_value = False  
        else:  
            await botev.finish("请输入: 开启 或 关闭")  
  
    elif ctype in ('multi', 'multi_search'):    
        parts = [p.strip() for p in value_str.replace('，', ',').split(',')]    
        final_value = []    
        for p in parts:    
            matched_c = None    
            for c in candidates:    
                if str(target_config.candidate_display(c)) == p:    
                    matched_c = c    
                    break    
            if matched_c is None:    
                for c in candidates:    
                    if str(c) == p:    
                        matched_c = c    
                        break    
            # NEW: fallback — match by ID prefix (part before ':')  
            if matched_c is None:  
                for c in candidates:  
                    c_str = str(c)  
                    if ':' in c_str and c_str.split(':')[0].strip() == p.strip():  
                        matched_c = c  
                        break  
            if matched_c is not None:    
                final_value.append(matched_c)    
            else:    
                displays = [str(target_config.candidate_display(c)) for c in candidates[:20]]    
                await botev.finish(f"值【{p}】不在候选范围\n可选: {', '.join(displays)}")  
  
    elif ctype == 'int':  
        try:  
            num = int(value_str)  
        except ValueError:  
            await botev.finish(f"请输入整数，可选: {', '.join(str(c) for c in candidates[:30])}")  
        if candidates and num not in candidates:  
            await botev.finish(f"值 {num} 不在可选范围\n可选: {', '.join(str(c) for c in candidates[:30])}")  
        final_value = num  
  
    elif ctype == 'single':  
        # 先按显示名匹配  
        for c in candidates:  
            if str(target_config.candidate_display(c)) == value_str:  
                final_value = c  
                break  
        # 再按原始值字符串匹配  
        if final_value is None:  
            for c in candidates:  
                if str(c) == value_str:  
                    final_value = c  
                    break  
        # 尝试类型转换匹配（如输入 "5000000" 匹配 int 候选值）  
        if final_value is None and candidates:  
            try:  
                converted = type(candidates[0])(value_str)  
                if converted in candidates:  
                    final_value = converted  
            except (ValueError, TypeError):  
                pass  
        if final_value is None:  
            displays = [str(target_config.candidate_display(c)) for c in candidates[:20]]  
            await botev.finish(f"值【{value_str}】不在候选范围\n可选: {', '.join(displays)}")  
  
    else:  
        final_value = value_str  
  
    if final_value is None:  
        await botev.finish("值解析失败")  
  
    acc.data.config[target_config.key] = final_value  
  
    # 显示结果  
    if isinstance(final_value, list):  
        if ctype == 'time':  
            display_val = f"{final_value[0]}:{final_value[1]}"  
        else:  
            display_val = ', '.join(str(target_config.candidate_display(v)) for v in final_value)  
    else:  
        display_val = str(target_config.candidate_display(final_value))  
  
    await botev.send(f"【{alias}】{target_module.name}\n{target_config.desc}: {display_val}")

@sv.on_prefix(f"{prefix}日常详情")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account  
async def daily_detail(botev: BotEvent, acc: Account):  
    alias = escape(acc.alias)  
    msg = await botev.message()  
  
    if not msg:  
        await botev.finish(  
            f"请指定模块序号或名称\n"  
            f"示例：{prefix}日常详情 6\n"  
            f"发送 {prefix}日常面板 查看模块序号"  
        )  
  
    indexed_modules = _get_daily_modules(acc)  
    module_target = msg[0]  
    success, failed = _match_modules([module_target], indexed_modules)  
    if failed:  
        await botev.finish(f"模块匹配失败: {failed[0]}")  
    mod_idx, target_module = success[0]  
  
    enabled = acc.data.config.get(target_module.key, target_module.default)  
    config_items = list(target_module.config.items())  
  
    header = ["序号", "选项", "当前值", "类型", "可选值"]  
    content = []  
  
    for oidx, (key, cfg) in enumerate(config_items, 1):  
        try:  
            display = target_module.get_config_display(key)  
            ctype = cfg.config_type  
            type_label = {  
                'bool': '布尔', 'int': '整数', 'single': '单选',  
                'multi': '多选', 'multi_search': '多选搜索',  
                'text': '文本', 'time': '时间',  
            }.get(ctype, ctype)  
  
            # 可选值摘要  
            if ctype == 'bool':  
                candidates_str = "开启 / 关闭"  
            elif ctype in ('text', 'time'):  
                candidates_str = "自由输入"  
            else:  
                try:  
                    cands = cfg.candidates  
                    if cands:  
                        displays = [str(cfg.candidate_display(c)) for c in cands]  
                        if len(displays) <= 8:  
                            candidates_str = ', '.join(displays)  
                        else:  
                            candidates_str = ', '.join(displays[:6]) + f'...共{len(cands)}项'  
                    else:  
                        candidates_str = "-"  
                except Exception:  
                    candidates_str = "-"  
  
            content.append([str(oidx), cfg.desc, display, type_label, candidates_str])  
        except Exception:  
            content.append([str(oidx), cfg.desc, "?", "?", "-"])  
  
    if not content:  
        await botev.finish(f"【{target_module.name}】没有子选项，仅支持开关\n使用 {prefix}日常开启/{prefix}日常关闭 {mod_idx}")  
  
    img = await drawer.draw(header, content)  
    status = "#成功" if enabled else "#跳过"  
    desc = f"\n说明: {target_module.description}" if target_module.description else ""  
    await botev.send(  
        f"【{alias}】{mod_idx}.{target_module.name}({target_module.key}) 当前:{'开启' if enabled else '关闭'}{desc}\n"  
        f"设置选项: {prefix}日常设置 {mod_idx} 选项序号 值\n"  
        + outp_b64(img)  
    )  
  

  
  
@sv.on_prefix(f"{prefix}日常面板")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account  
async def daily_panel(botev: BotEvent, acc: Account):  
    alias = escape(acc.alias)  
    indexed_modules = _get_daily_modules(acc)  
  
    if not indexed_modules:  
        await botev.finish("未找到日常模块")  
  
    # 构建每行数据: [序号, 功能名, 状态]  
    items = []  
    for idx, m in indexed_modules:  
        enabled = acc.data.config.get(m.key, m.default)  
        status = "#成功" if enabled else "#跳过"  
        items.append([str(idx), m.name or m.key, status])  
  
    # 分成 3 列  
    num_cols = 3  
    rows_per_col = math.ceil(len(items) / num_cols)  
  
    header = ["序号", "功能", "状态"]  
    images = []  
    for i in range(num_cols):  
        chunk = items[i * rows_per_col : (i + 1) * rows_per_col]  
        if chunk:  
            img = await drawer.draw(header, chunk)  
            images.append(img)  
  
    # 水平拼接  
    if len(images) == 1:  
        final_img = images[0]  
    else:  
        widths, heights = zip(*(img.size for img in images))  
        max_height = max(heights)  
        total_width = sum(widths)  
        bg = drawer.color().get('bg', '#222529')  
        final_img = Image.new('RGB', (total_width, max_height), bg)  
        x_offset = 0  
        for img in images:  
            final_img.paste(img, (x_offset, 0))  
            x_offset += img.size[0]  
  
    await botev.send(f"【{alias}】日常面板\n" + outp_b64(final_img))  
  
  
async def _daily_enable_apply(acc: Account, msg: list) -> str:  
    alias = escape(acc.alias)  
    if not msg:  
        return f"【{alias}】请指定序号或功能名，多个用空格分隔"  
    indexed_modules = _get_daily_modules(acc)  
    if msg[0].lower() in ('all', '全部'):  
        success, failed = indexed_modules, []  
    else:  
        success, failed = _match_modules(msg, indexed_modules)  
    toggled = []  
    for idx, m in success:  
        current = acc.data.config.get(m.key, m.default)  
        if current:  
            failed.append(f"{idx}.{m.name}(已开启)")  
        else:  
            acc.data.config[m.key] = True  
            toggled.append(f"{idx}.{m.name}")  
    lines = []  
    if toggled:  
        lines.append("已开启: " + ", ".join(toggled))  
    if failed:  
        lines.append("跳过: " + ", ".join(failed))  
    return f"【{alias}】\n" + "\n".join(lines)  
  
  
@sv.on_prefix(f"{prefix}日常开启")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account_iter(_daily_enable_apply)  
async def daily_enable(botev: BotEvent, acc: Account):  
    msg = await botev.message()  
    if not msg:  
        await botev.finish(  
            f"请指定序号或功能名，多个用空格分隔\n"  
            f"示例：{prefix}日常开启 1 3 5\n"  
            f"示例：{prefix}日常开启 免费扭蛋 普通扭蛋\n"  
            f"示例：{prefix}日常开启 all\n"  
            f"发送 {prefix}日常面板 查看序号"  
        )  
    await botev.send(await _daily_enable_apply(acc, msg)) 
  
  
async def _daily_disable_apply(acc: Account, msg: list) -> str:  
    alias = escape(acc.alias)  
    if not msg:  
        return f"【{alias}】请指定序号或功能名，多个用空格分隔"  
    indexed_modules = _get_daily_modules(acc)  
    if msg[0].lower() in ('all', '全部'):  
        success, failed = indexed_modules, []  
    else:  
        success, failed = _match_modules(msg, indexed_modules)  
    toggled = []  
    for idx, m in success:  
        current = acc.data.config.get(m.key, m.default)  
        if not current:  
            failed.append(f"{idx}.{m.name}(已关闭)")  
        else:  
            acc.data.config[m.key] = False  
            toggled.append(f"{idx}.{m.name}")  
    lines = []  
    if toggled:  
        lines.append("已关闭: " + ", ".join(toggled))  
    if failed:  
        lines.append("跳过: " + ", ".join(failed))  
    return f"【{alias}】\n" + "\n".join(lines)  
  
  
@sv.on_prefix(f"{prefix}日常关闭")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account_iter(_daily_disable_apply)  
async def daily_disable(botev: BotEvent, acc: Account):  
    msg = await botev.message()  
    if not msg:  
        await botev.finish(  
            f"请指定序号或功能名，多个用空格分隔\n"  
            f"示例：{prefix}日常关闭 2 4 6\n"  
            f"示例：{prefix}日常关闭 免费扭蛋 普通扭蛋\n"  
            f"示例：{prefix}日常关闭 all\n"  
            f"发送 {prefix}日常面板 查看序号"  
        )  
    await botev.send(await _daily_disable_apply(acc, msg))

@register_tool("清除编队", "clear_my_party")  
async def clear_my_party_tool(botev: BotEvent):  
    await botev.send("请稍等")  
    msg = await botev.message()  
    clear_tab_start_num = 1  
    clear_party_start_num = 1  
    clear_team_num = 1  
    try:  
        clear_tab_start_num = int(msg[0])  
        del msg[0]  
    except:  
        pass  
    try:  
        clear_party_start_num = int(msg[0])  
        del msg[0]  
    except:  
        pass  
    try:  
        clear_team_num = int(msg[0])  
        del msg[0]  
    except:  
        pass  
    config = {  
        "clear_tab_start_num": clear_tab_start_num,  
        "clear_party_start_num": clear_party_start_num,  
        "clear_team_num": clear_team_num,  
    }  
    return config
  
@register_tool("保存ex状态", "save_ex_state")  
async def save_ex_state_tool(botev: BotEvent):  
    await botev.send("请稍等")  
    return {}  
  
@register_tool("恢复ex状态", "restore_ex_state")  
async def restore_ex_state_tool(botev: BotEvent):  
    await botev.send("请稍等")  
    return {}  

@sv.on_prefix(f"{prefix}pjjc自动换防")
@wrap_hoshino_event
@wrap_accountmgr
@wrap_account
async def pjjc_auto_def_switch(botev: BotEvent, acc):
    alias = getattr(acc, 'alias', '未知账号')
    sender_qq = await botev.send_qq()

    # 检查是否已有运行中的任务
    if sender_qq in _auto_def_stop_events:
        await botev.finish(f"已有正在运行的自动换防任务，请先发送 {prefix}终止换防")

    stop_event = asyncio.Event()
    _auto_def_stop_events[sender_qq] = stop_event

    # 后台循环不再持有 acc 上下文，先把需要的信息取出来
    qid = acc.qq
    token = acc.token

    await botev.send(
        f"到达05:00将自动终止\n"
        f"{alias} pjjc自动换防已开启\n"
        f"每2秒检测被刺记录，被刺立即换防\n"
        f"未被刺不换防\n"
        f"清日常/定时任务执行时自动让路，结束后继续\n"
        f"发送 {prefix}终止换防 可停止"
    )

    # 放到后台执行：立即释放账号锁，避免长期独占导致清日常/定时任务无法执行
    asyncio.get_event_loop().create_task(
        _auto_def_loop(botev, sender_qq, qid, alias, token, stop_event)
    )


async def _auto_def_loop(botev: BotEvent, sender_qq, qid, alias, token, stop_event):
    """自动换防后台循环。

    每一轮只短时持有账号锁与 client，检测完立即释放；
    检测到清日常/定时任务运行时暂停让路，等其结束后自动继续。
    """
    import itertools
    import random
    from datetime import datetime as _dt, timedelta
    from .autopcr.core.pcrclient import eLoginStatus
    from .autopcr.model.common import DeckListData
    from .autopcr.model.enums import ePartyType

    shuffle_count = 0
    check_interval = 2
    known_log_ids = set()
    baseline_inited = False

    now = _dt.now()
    deadline = now.replace(hour=5, minute=0, second=0, microsecond=0)
    if now >= deadline:
        deadline += timedelta(days=1)

    mark_pjjc_active(token)

    async def do_shuffle(client):
        info = await client.get_grand_arena_info()
        limit_info = info.update_deck_times_limit
        if limit_info.round_times == limit_info.round_max_limited_times:
            ok_time = db.format_time(db.parse_time(limit_info.round_end_time))
            return None, f"已达到换防次数上限{limit_info.round_max_limited_times}，请于{ok_time}后再试，自动换防终止"
        if limit_info.daily_times == limit_info.daily_max_limited_times:
            return None, f"已达到每日换防次数上限{limit_info.daily_max_limited_times}，自动换防终止"

        limit_msg = ""
        if limit_info.round_times:
            limit_msg = f"{db.format_time(db.parse_time(limit_info.round_end_time))}刷新"

        team_cnt = 3
        teams = [list(x) for x in itertools.permutations(range(team_cnt))]
        teams = [x for x in teams if all(x[i] != i for i in range(team_cnt))]
        ids = random.choice(teams)

        deck_list = []
        for i in range(team_cnt):
            deck_number_src = getattr(ePartyType, f"GRAND_ARENA_DEF_{i + 1}")
            units = client.data.deck_list[deck_number_src]
            units_id = [getattr(units, f"unit_id_{j + 1}") for j in range(5)]

            deck = DeckListData()
            deck.deck_number = getattr(ePartyType, f"GRAND_ARENA_DEF_{ids[i] + 1}")
            deck.unit_list = units_id
            deck_list.append(deck)

        deck_list.sort(key=lambda x: x.deck_number)
        await client.deck_update_list(deck_list)

        shuffle_msg = '\n'.join([f"队伍{i + 1} -> 位置{ids[i] + 1}" for i in range(team_cnt)])
        result_msg = (
            f"{shuffle_msg}\n"
            f"本轮换防次数{limit_info.round_times + 1}/{limit_info.round_max_limited_times}，{limit_msg}\n"
            f"今日换防次数{limit_info.daily_times + 1}/{limit_info.daily_max_limited_times}"
        )
        return ids, result_msg

    try:
        while True:
            # 终止信号
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=check_interval)
                await botev.send(f"{alias} 收到终止信号，自动换防已停止，共执行换防{shuffle_count}次")
                return
            except asyncio.TimeoutError:
                pass
            # 到达05:00强制终止
            if _dt.now() >= deadline:
                await botev.send(f"{alias} 已到05:00，自动换防已强制终止，共执行换防{shuffle_count}次")
                return

            # 清日常/定时任务优先：暂停让路，结束后继续
            if cron_is_busy(token):
                await botev.send(f"{alias} 检测到清日常/定时任务执行中，自动换防暂停，等待其结束后继续")
                await wait_cron_idle(token)
                baseline_inited = False  # 期间账号状态可能变化，重建基线
                await botev.send(f"{alias} 清日常/定时任务已结束，自动换防继续")
                continue

            # 短时持锁做一次检测
            try:
                async with usermgr.load(qid) as accmgr:
                    async with accmgr.load(alias) as acc:
                        client = acc.client
                        await client.activate()
                        try:
                            if client.logged == eLoginStatus.NOT_LOGGED or not client.data.ready:
                                await client.login()

                            history_resp = await client.get_grand_arena_history()
                            hlist = history_resp.grand_arena_history_list or []
                            if not baseline_inited:
                                for h in hlist:
                                    known_log_ids.add(h.log_id)
                                baseline_inited = True
                            else:
                                new_attacks = []
                                for h in hlist:
                                    if h.log_id not in known_log_ids:
                                        known_log_ids.add(h.log_id)
                                        if not h.is_challenge:
                                            opponent = h.opponent_user
                                            attack_time = _dt.fromtimestamp(h.versus_time)
                                            new_attacks.append(f"{opponent.user_name}({opponent.viewer_id}) {attack_time} 被刺")

                                if new_attacks:
                                    attack_msg = "\n".join(new_attacks)
                                    result = await do_shuffle(client)
                                    if result[0] is None:
                                        await botev.send(
                                            f"{alias} 检测到被刺记录：\n{attack_msg}\n"
                                            f"尝试立即换防但{result[1]}"
                                        )
                                        break
                                    shuffle_count += 1
                                    await botev.send(
                                        f"{alias} 检测到被刺记录：\n{attack_msg}\n"
                                        f"已立即执行第{shuffle_count}次换防！\n"
                                        f"{result[1]}\n"
                                        f"正在下线并重新上线..."
                                    )
                                    # 换防后重建基线，避免把本次操作误判为新的被刺
                                    known_log_ids.clear()
                                    history_resp2 = await client.get_grand_arena_history()
                                    for h2 in (history_resp2.grand_arena_history_list or []):
                                        known_log_ids.add(h2.log_id)
                                    await botev.send(f"{alias} 已重新上线，继续每2秒检测被刺")
                        finally:
                            client.deactivate()
            except Exception as e:
                logger.error(f"pjjc自动换防检测出错: {str(e)}")
                # 首次初始化就失败（多半是登录失败），直接终止，避免刷屏重试
                if not baseline_inited:
                    await botev.send(f"{alias} 自动换防初始化失败: {str(e)[:200]}")
                    return

        await botev.send(f"{alias} pjjc自动换防已结束，共执行换防{shuffle_count}次")
    finally:
        mark_pjjc_inactive(token)
        _auto_def_stop_events.pop(sender_qq, None)
  
  
@sv.on_fullmatch(f"{prefix}终止换防")  
@wrap_hoshino_event  
async def pjjc_stop_auto_def(botev: BotEvent):  
    sender_qq = await botev.send_qq()  
    if sender_qq in _auto_def_stop_events:  
        _auto_def_stop_events[sender_qq].set()  
    else:  
        await botev.send("当前没有正在运行的自动换防任务")

@sv.on_prefix(f"{prefix}pjjc自动换组")
@wrap_hoshino_event
@wrap_accountmgr
@wrap_account
async def pjjc_auto_regroup_switch(botev: BotEvent, acc):
    alias = getattr(acc, 'alias', '未知账号')
    sender_qq = await botev.send_qq()

    if sender_qq in _auto_regroup_stop_events:
        await botev.finish(f"已有正在运行的自动换组任务，请先发送 {prefix}终止换组")

    # 从账号配置 pjjc_rotate_teams 读取多组阵容（先用 pjjc定时轮换防守 模块配置好）
    text = acc.data.config.get("pjjc_rotate_teams", "") or ""
    blocks = [b for b in text.split("\n\n") if b.strip()]
    groups = []
    unknown = []
    for block in blocks:
        lines = [l for l in block.splitlines() if l.strip()]
        if len(lines) != 3:
            await botev.finish(f"每组必须恰好3支队伍，检测到{len(lines)}行")
        teams = []
        for line in lines:
            units = []
            for name in line.strip().split():
                uid = get_id_from_name(name)
                if uid:
                    units.append(uid * 100 + 1)
                elif name and name[0].isdigit() and get_id_from_name(name[1:]):
                    units.append(get_id_from_name(name[1:]) * 100 + 1)
                else:
                    unknown.append(name)
            teams.append(units)
        groups.append(teams)
    if unknown:
        await botev.finish(f"未知昵称{', '.join(unknown)}")
    if not groups:
        await botev.finish(f"未配置阵容组，请在【pjjc定时轮换防守】里填写 pjjc_rotate_teams")

    stop_event = asyncio.Event()
    _auto_regroup_stop_events[sender_qq] = stop_event

    qid = acc.qq
    token = acc.token

    await botev.send(
        f"{alias} pjjc自动换组已开启（共{len(groups)}组）\n"
        f"每2秒检测被刺记录，被刺立即随机换组（不重复上一组）\n"
        f"清日常/定时任务执行时自动让路，结束后继续\n"
        f"发送 {prefix}终止换组 可停止"
    )

    asyncio.get_event_loop().create_task(
        _auto_regroup_loop(botev, sender_qq, qid, alias, token, stop_event, groups)
    )


async def _auto_regroup_loop(botev: BotEvent, sender_qq, qid, alias, token, stop_event, groups):
    """自动换组后台循环，逻辑同自动换防，只是换组而非错排。"""
    import random
    from datetime import datetime as _dt, timedelta
    from .autopcr.core.pcrclient import eLoginStatus
    from .autopcr.model.common import DeckListData
    from .autopcr.model.enums import ePartyType

    shuffle_count = 0
    check_interval = 2
    last_group = -1
    known_log_ids = set()
    baseline_inited = False

    now = _dt.now()
    deadline = now.replace(hour=5, minute=0, second=0, microsecond=0)
    if now >= deadline:
        deadline += timedelta(days=1)

    mark_pjjc_active(token)

    async def do_regroup(client):
        nonlocal last_group
        info = await client.get_grand_arena_info()
        limit_info = info.update_deck_times_limit
        if limit_info.round_times == limit_info.round_max_limited_times:
            ok_time = db.format_time(db.parse_time(limit_info.round_end_time))
            return None, f"已达到换防次数上限{limit_info.round_max_limited_times}，请于{ok_time}后再试，自动换组终止"
        if limit_info.daily_times == limit_info.daily_max_limited_times:
            return None, f"已达到每日换防次数上限{limit_info.daily_max_limited_times}，自动换组终止"

        limit_msg = ""
        if limit_info.round_times:
            limit_msg = f"{db.format_time(db.parse_time(limit_info.round_end_time))}刷新"

        candidates = [i for i in range(len(groups)) if i != last_group] or list(range(len(groups)))
        gi = random.choice(candidates)
        last_group = gi

        selected = groups[gi][:]
        random.shuffle(selected)
        deck_list = []
        for i in range(3):
            deck = DeckListData()
            deck.deck_number = getattr(ePartyType, f"GRAND_ARENA_DEF_{i + 1}")
            deck.unit_list = selected[i]
            deck_list.append(deck)
        deck_list.sort(key=lambda x: x.deck_number)
        await client.deck_update_list(deck_list)

        result_msg = (
            f"已切换到第{gi + 1}组\n"
            f"本轮换防次数{limit_info.round_times + 1}/{limit_info.round_max_limited_times}，{limit_msg}\n"
            f"今日换防次数{limit_info.daily_times + 1}/{limit_info.daily_max_limited_times}"
        )
        return gi, result_msg

    try:
        while True:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=check_interval)
                await botev.send(f"{alias} 收到终止信号，自动换组已停止，共执行换组{shuffle_count}次")
                return
            except asyncio.TimeoutError:
                pass
            if _dt.now() >= deadline:
                await botev.send(f"{alias} 已到05:00，自动换组已强制终止，共执行换组{shuffle_count}次")
                return

            # 清日常/定时任务优先：暂停让路，结束后继续
            if cron_is_busy(token):
                await botev.send(f"{alias} 检测到清日常/定时任务执行中，自动换组暂停，等待其结束后继续")
                await wait_cron_idle(token)
                baseline_inited = False
                await botev.send(f"{alias} 清日常/定时任务已结束，自动换组继续")
                continue

            try:
                async with usermgr.load(qid) as accmgr:
                    async with accmgr.load(alias) as acc:
                        client = acc.client
                        await client.activate()
                        try:
                            if client.logged == eLoginStatus.NOT_LOGGED or not client.data.ready:
                                await client.login()

                            history_resp = await client.get_grand_arena_history()
                            hlist = history_resp.grand_arena_history_list or []
                            if not baseline_inited:
                                for h in hlist:
                                    known_log_ids.add(h.log_id)
                                baseline_inited = True
                            else:
                                new_attacks = []
                                for h in hlist:
                                    if h.log_id not in known_log_ids:
                                        known_log_ids.add(h.log_id)
                                        if not h.is_challenge:
                                            opponent = h.opponent_user
                                            attack_time = _dt.fromtimestamp(h.versus_time)
                                            new_attacks.append(f"{opponent.user_name}({opponent.viewer_id}) {attack_time} 被刺")

                                if new_attacks:
                                    attack_msg = "\n".join(new_attacks)
                                    result = await do_regroup(client)
                                    if result[0] is None:
                                        await botev.send(
                                            f"{alias} 检测到被刺记录：\n{attack_msg}\n"
                                            f"尝试立即换组但{result[1]}"
                                        )
                                        break
                                    shuffle_count += 1
                                    await botev.send(
                                        f"{alias} 检测到被刺记录：\n{attack_msg}\n"
                                        f"已立即执行第{shuffle_count}次换组！\n"
                                        f"{result[1]}\n"
                                        f"正在下线并重新上线..."
                                    )
                                    known_log_ids.clear()
                                    history_resp2 = await client.get_grand_arena_history()
                                    for h2 in (history_resp2.grand_arena_history_list or []):
                                        known_log_ids.add(h2.log_id)
                                    await botev.send(f"{alias} 已重新上线，继续每2秒检测被刺")
                        finally:
                            client.deactivate()
            except Exception as e:
                logger.error(f"pjjc自动换组检测出错: {str(e)}")
                if not baseline_inited:
                    await botev.send(f"{alias} 自动换组初始化失败: {str(e)[:200]}")
                    return

        await botev.send(f"{alias} pjjc自动换组已结束，共执行换组{shuffle_count}次")
    finally:
        mark_pjjc_inactive(token)
        _auto_regroup_stop_events.pop(sender_qq, None)
  
  
@sv.on_fullmatch(f"{prefix}终止换组")  
@wrap_hoshino_event  
async def pjjc_stop_auto_regroup(botev: BotEvent):  
    sender_qq = await botev.send_qq()  
    if sender_qq in _auto_regroup_stop_events:  
        _auto_regroup_stop_events[sender_qq].set()  
    else:  
        await botev.send("当前没有正在运行的自动换组任务")
        
@register_tool("黎明界刷开局", "labyrinth_start_reroll")
async def labyrinth_start_reroll(botev: BotEvent):
    await botev.send("请稍等")  
    guild_id = 0
    msg = await botev.message()
    try:
        for guild in db.labyrinth_enter_guild.values():
            if msg[0] in guild.guild_name.replace(r"\n", ""):
                guild_id = guild.guild_id
                del msg[0]
                break
    except:
        pass
    if guild_id == 0:
        await botev.finish(f"未找到公会，请输入包含以下公会名字：" + "\n".join([guild.guild_name.replace(r"\n", "") for guild in db.labyrinth_enter_guild.values()]))
    return {
            "labyrinth_reroll_guild_id": guild_id,
    }

@register_tool("黎明界积分", "labyrinth_point_query")  
async def labyrinth_point_query(botev: BotEvent):  
    await botev.send("请稍等")  
    return {}

def _compute_daily_reorder(acc: Account, args: list):  
    """对单个真实账号计算并写入清日常顺序，返回 (是否更新, 提示文本)。不做任何 botev 交互。"""  
    alias = escape(acc.alias)  
    indexed_modules = _get_daily_modules(acc)  
  
    # 重置：清掉自定义顺序，回到默认顺序  
    if len(args) == 1 and args[0] in ("重置", "reset", "默认"):  
        acc.data.config.pop(DAILY_ORDER_KEY, None)  
        return True, f"【{alias}】已恢复默认清日常顺序"  
  
    if len(args) < 2:  
        return False, f"【{alias}】至少需要两个参数：锚点功能 + 要挪到其后的功能"  
  
    # 第一个参数 = 锚点功能  
    anchor_success, anchor_failed = _match_modules([args[0]], indexed_modules)  
    if not anchor_success:  
        return False, f"【{alias}】锚点功能匹配失败: {anchor_failed[0] if anchor_failed else args[0]}"  
    anchor_module = anchor_success[0][1]  
  
    # 其余参数 = 要挪到锚点后面的功能  
    move_success, move_failed = _match_modules(args[1:], indexed_modules)  
  
    move_keys = []  
    for idx, m in move_success:  
        if m.key != anchor_module.key and m.key not in move_keys:  
            move_keys.append(m.key)  
  
    if not move_keys:  
        return False, f"【{alias}】要挪动的功能不能为空，且不能与锚点相同"  
  
    # 基于当前顺序重排：先剔除待挪动项，遍历到锚点后再把它们插进去  
    order = []  
    for idx, m in indexed_modules:  
        if m.key in move_keys:  
            continue  
        order.append(m.key)  
        if m.key == anchor_module.key:  
            order.extend(move_keys)  
  
    acc.data.config[DAILY_ORDER_KEY] = order  
  
    moved_names = ", ".join(acc.modules_list.get_module_from_key(k).name for k in move_keys)  
    lines = [f"已将 [{moved_names}] 挪到 [{anchor_module.name}] 之后"]  
    if move_failed:  
        lines.append("跳过: " + ", ".join(move_failed))  
    return True, f"【{alias}】清日常顺序已更新\n" + "\n".join(lines)  
  
  
@sv.on_prefix(f"{prefix}清日常排序")  
@wrap_hoshino_event  
@wrap_accountmgr  
async def daily_reorder(botev: BotEvent, accmgr: AccountManager):  
    msg = await botev.message()  
  
    # ===== 「所有」分支：逐个真实账号修改，不走 BATCH_RUNNER =====  
    if msg and msg[0] == '所有':  
        del msg[0]  
        if not msg:  
            await botev.finish(  
                f"把指定功能挪到某个功能之后\n"  
                f"第一个是锚点功能，其余是要挪到它后面的功能\n"  
                f"示例：{prefix}清日常排序所有 5 1 3  (把1、3挪到5后面)\n"  
                f"发送 {prefix}清日常排序 重置 可恢复默认顺序"  
            )  
        results = []  
        for alias in accmgr.accounts():  
            async with accmgr.load(alias) as acc:  
                ok, text = _compute_daily_reorder(acc, list(msg))  
                results.append(text)  
        await botev.finish("\n".join(results) if results else "没有可修改的账号")  
  
    # ===== 其余情况：解析出单个账号（复刻原 wrap_account 行为）=====  
    alias = msg[0] if msg else ""  
    if alias == '批量':  
        alias = BATCHINFO  
        del msg[0]  
    elif alias not in accmgr.accounts():  
        resolved = accmgr.resolve_alias(alias)  
        if resolved:  
            alias = resolved  
            del msg[0]  
        else:  
            alias = accmgr.default_account  
    else:  
        del msg[0]  
  
    if alias != BATCHINFO and len(list(accmgr.accounts())) == 1:  
        alias = list(accmgr.accounts())[0]  
  
    if alias != BATCHINFO and alias not in accmgr.accounts():  
        if alias:  
            await botev.finish(f"未找到昵称为【{alias}】的账号")  
        else:  
            await botev.finish(f"存在多账号且未找到默认账号，请指定昵称")  
  
    if not msg:  
        await botev.finish(  
            f"把指定功能挪到某个功能之后\n"  
            f"第一个是锚点功能，其余是要挪到它后面的功能\n"  
            f"示例：{prefix}清日常排序 5 1 3  (把1、3挪到5后面)\n"  
            f"发送 {prefix}日常面板 查看当前序号\n"  
            f"发送 {prefix}清日常排序 重置 可恢复默认顺序"  
        )  
  
    async with accmgr.load(alias, force_use_all=(alias == BATCHINFO)) as acc:  
        ok, text = _compute_daily_reorder(acc, list(msg))  
    await botev.finish(text)

def _get_cron_modules(acc):  
    """获取定时(cron)模块列表（带序号），返回 [(idx, module), ...]"""  
    modules = acc.modules_list.get_modules_list('cron')  
    return [(i + 1, m) for i, m in enumerate(modules)]

@sv.on_prefix(f"{prefix}定时面板")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account  
async def cron_panel(botev: BotEvent, acc: Account):  
    alias = escape(acc.alias)  
    indexed_modules = _get_cron_modules(acc)  
    if not indexed_modules:  
        await botev.finish("未找到定时任务")  
  
    lines = [f"【{alias}】定时面板", ""]  
    lines.append(f"{'序号':>4}  {'任务':<12}  {'时间':<7}  状态")  
    lines.append("-" * 40)  
    for idx, m in indexed_modules:  
        enabled = acc.data.config.get(m.key, m.default)  
        status = "开启" if enabled else "关闭"  
        name = m.name or m.key  
        try:  
            time_val = m.get_config_display(f"time_{m.key}")  
        except Exception:  
            time_val = "-"  
        lines.append(f"{idx:>4}  {name:<12}  {time_val:<7}  {status}")  
    lines.append("")  
    lines.append(f"详情: {prefix}定时详情 序号")  
    lines.append(f"开关: {prefix}定时开关 序号")  
    await botev.send("\n".join(lines))  
  
  
@sv.on_prefix(f"{prefix}定时详情")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account  
async def cron_detail(botev: BotEvent, acc: Account):  
    alias = escape(acc.alias)  
    msg = await botev.message()  
    if not msg:  
        await botev.finish(  
            f"请指定定时任务序号或名称\n"  
            f"示例：{prefix}定时详情 1\n"  
            f"发送 {prefix}定时面板 查看任务序号"  
        )  
  
    indexed_modules = _get_cron_modules(acc)  
    success, failed = _match_modules([msg[0]], indexed_modules)  
    if failed:  
        await botev.finish(f"任务匹配失败: {failed[0]}")  
    mod_idx, target_module = success[0]  
  
    enabled = acc.data.config.get(target_module.key, target_module.default)  
    config_items = list(target_module.config.items())  
  
    desc = f"\n说明: {target_module.description}" if target_module.description else ""  
    lines = [  
        f"【{alias}】{mod_idx}.{target_module.name}({target_module.key}) "  
        f"当前:{'开启' if enabled else '关闭'}{desc}",  
        ""  
    ]  
    for oidx, (key, cfg) in enumerate(config_items, 1):  
        try:  
            display = target_module.get_config_display(key)  
            ctype = cfg.config_type  
            type_label = {  
                'bool': '布尔', 'int': '整数', 'single': '单选',  
                'multi': '多选', 'multi_search': '多选搜索',  
                'text': '文本', 'time': '时间',  
            }.get(ctype, ctype)  
            if ctype == 'bool':  
                candidates_str = "开启 / 关闭"  
            elif ctype in ('text', 'time'):  
                candidates_str = "自由输入"  
            else:  
                try:  
                    cands = cfg.candidates  
                    if cands:  
                        displays = [str(cfg.candidate_display(c)) for c in cands]  
                        if len(displays) <= 8:  
                            candidates_str = ', '.join(displays)  
                        else:  
                            candidates_str = ', '.join(displays[:6]) + f'...共{len(cands)}项'  
                    else:  
                        candidates_str = "-"  
                except Exception:  
                    candidates_str = "-"  
            lines.append(f"  {oidx}. {cfg.desc}")  
            lines.append(f"     当前: {display}  类型: {type_label}")  
            lines.append(f"     可选: {candidates_str}")  
        except Exception:  
            lines.append(f"  {oidx}. {cfg.desc} (读取失败)")  
    lines.append("")  
    lines.append(f"设置选项: {prefix}定时设置 {mod_idx} 选项序号 值")  
    lines.append(f"开关任务: {prefix}定时开关 {mod_idx}")  
    await botev.send("\n".join(lines))  
  
  
async def _cron_toggle_apply(acc: Account, msg: list) -> str:  
    alias = escape(acc.alias)  
    if not msg:  
        return f"【{alias}】请指定序号或任务名，多个用空格分隔"  
    indexed_modules = _get_cron_modules(acc)  
    if msg[0].lower() in ('all', '全部'):  
        success, failed = indexed_modules, []  
    else:  
        success, failed = _match_modules(msg, indexed_modules)  
    enabled_list = []  
    disabled_list = []  
    for idx, m in success:  
        current = acc.data.config.get(m.key, m.default)  
        new_val = not current  
        acc.data.config[m.key] = new_val  
        if new_val:  
            enabled_list.append(f"{idx}.{m.name}")  
        else:  
            disabled_list.append(f"{idx}.{m.name}")  
    lines = []  
    if enabled_list:  
        lines.append("已开启: " + ", ".join(enabled_list))  
    if disabled_list:  
        lines.append("已关闭: " + ", ".join(disabled_list))  
    if failed:  
        lines.append("跳过: " + ", ".join(failed))  
    return f"【{alias}】\n" + "\n".join(lines)  
  
  
@sv.on_prefix(f"{prefix}定时开关")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account_iter(_cron_toggle_apply)  
async def cron_toggle(botev: BotEvent, acc: Account):  
    msg = await botev.message()  
    if not msg:  
        await botev.finish(  
            f"请指定序号或任务名，多个用空格分隔\n"  
            f"示例：{prefix}定时开关 1 3\n"  
            f"示例：{prefix}定时开关 all\n"  
            f"发送 {prefix}定时面板 查看序号"  
        )  
    await botev.send(await _cron_toggle_apply(acc, msg)) 
  
async def _cron_set_apply(acc: Account, msg: list) -> str:  
    alias = escape(acc.alias)  
    if not msg:  
        return (  
            f"【{alias}】格式：\n"  
            f"  {prefix}定时设置 任务序号          查看选项\n"  
            f"  {prefix}定时设置 任务序号 选项序号      查看可选值\n"  
            f"  {prefix}定时设置 任务序号 选项序号 值    设置\n"  
            f"发送 {prefix}定时面板 查看任务序号"  
        )  
    indexed_modules = _get_cron_modules(acc)  
    success, failed = _match_modules([msg[0]], indexed_modules)  
    if failed:  
        return f"【{alias}】任务匹配失败: {failed[0]}"  
    mod_idx, target_module = success[0]  
  
    config_items = list(target_module.config.items())  
  
    # 只传任务：显示选项列表  
    if len(msg) == 1:  
        enabled = acc.data.config.get(target_module.key, target_module.default)  
        status = "开启" if enabled else "关闭"  
        lines = [f"【{alias}】{mod_idx}.{target_module.name} (当前:{status})", ""]  
        for oidx, (key, cfg) in enumerate(config_items, 1):  
            try:  
                display = target_module.get_config_display(key)  
                type_label = {  
                    'bool': '布尔', 'int': '整数', 'single': '单选',  
                    'multi': '多选', 'multi_search': '多选搜索',  
                    'text': '文本', 'time': '时间',  
                }.get(cfg.config_type, cfg.config_type)  
                lines.append(f"  {oidx}. {cfg.desc}: {display} ({type_label})")  
            except Exception:  
                lines.append(f"  {oidx}. {cfg.desc}: ? (?)")  
        lines.append("")  
        lines.append(f"查看可选值: {prefix}定时设置 {mod_idx} 选项序号")  
        lines.append(f"直接设置: {prefix}定时设置 {mod_idx} 选项序号 值")  
        return "\n".join(lines)  
  
    # 匹配选项  
    option_target = msg[1]  
    target_config = None  
    option_idx = None  
    if option_target.isdigit():  
        oidx = int(option_target)  
        if 1 <= oidx <= len(config_items):  
            option_idx = oidx  
            target_config = config_items[oidx - 1][1]  
    if not target_config:  
        for oidx, (key, cfg) in enumerate(config_items, 1):  
            if cfg.desc == option_target or key == option_target:  
                option_idx = oidx  
                target_config = cfg  
                break  
    if not target_config:  
        options = ', '.join(f"{i}.{cfg.desc}" for i, (_, cfg) in enumerate(config_items, 1))  
        return f"未找到选项【{option_target}】\n可用: {options}"  
  
    ctype = target_config.config_type  
    current_display = target_module.get_config_display(target_config.key)  
  
    # 只传任务+选项：显示候选值  
    if len(msg) == 2:  
        try:  
            candidates = target_config.candidates  
        except Exception:  
            candidates = []  
        if ctype == 'text':  
            return (  
                f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
                f"当前: {current_display}\n类型: 文本，直接输入内容\n"  
                f"设置: {prefix}定时设置 {mod_idx} {option_idx} 你的文本"  
            )  
        elif ctype == 'time':  
            return (  
                f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
                f"当前: {current_display}\n类型: 时间，格式 HH:MM\n"  
                f"设置: {prefix}定时设置 {mod_idx} {option_idx} 05:30"  
            )  
        elif ctype == 'bool':  
            return (  
                f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
                f"当前: {current_display}\n可选: 开启 / 关闭\n"  
                f"设置: {prefix}定时设置 {mod_idx} {option_idx} 开启"  
            )  
        if not candidates:  
            return (  
                f"【{target_module.name}】{option_idx}.{target_config.desc}\n"  
                f"当前: {current_display}\n无预设候选值，直接输入值"  
            )  
        current_value = target_config.get_value()  
        lines = [f"【{target_module.name}】{option_idx}.{target_config.desc}",  
                 f"当前: {current_display}", ""]  
        for c in candidates[:50]:  
            display = str(target_config.candidate_display(c))  
            if ctype in ('multi', 'multi_search'):  
                selected = " [已选]" if (isinstance(current_value, list) and c in current_value) else ""  
            else:  
                selected = " [当前]" if c == current_value else ""  
            lines.append(f"  {display}{selected}")  
        if len(candidates) > 50:  
            lines.append(f"  ...共{len(candidates)}项，建议去网页配置")  
        if ctype in ('multi', 'multi_search'):  
            hint = f"多选用逗号分隔: {prefix}定时设置 {mod_idx} {option_idx} 值1,值2"  
        elif ctype == 'int':  
            hint = f"直接输入数字: {prefix}定时设置 {mod_idx} {option_idx} {candidates[0]}"  
        else:  
            hint = f"输入候选值: {prefix}定时设置 {mod_idx} {option_idx} {str(target_config.candidate_display(candidates[0]))}"  
        lines.append("")  
        lines.append(hint)  
        return "\n".join(lines)  
  
    # 设置值  
    value_str = ' '.join(msg[2:])  
    if value_str in ('清空', '空', 'clear', 'none', '无'):  
        if ctype in ('multi', 'multi_search'):  
            final_value = []  
        elif ctype == 'text':  
            final_value = ""  
        elif ctype == 'bool':  
            final_value = False  
        else:  
            final_value = target_config.default  
        acc.data.config[target_config.key] = final_value  
        if isinstance(final_value, list):  
            display_val = '(空)' if not final_value else ', '.join(  
                str(target_config.candidate_display(v)) for v in final_value)  
        else:  
            display_val = str(target_config.candidate_display(final_value)) if final_value is not None else '(空)'  
        return f"【{alias}】{target_module.name}\n{target_config.desc}: {display_val}"  
  
    try:  
        candidates = target_config.candidates  
    except Exception:  
        candidates = []  
    final_value = None  
  
    if ctype == 'text':  
        final_value = value_str  
    elif ctype == 'time':  
        tp = value_str.replace('：', ':').split(':')  
        if len(tp) != 2:  
            tp = value_str.split()  
        if len(tp) != 2:  
            return "时间格式错误，请输入 HH:MM，如 05:30"  
        try:  
            h, m = int(tp[0]), int(tp[1])  
            if not (0 <= h < 24 and 0 <= m < 60):  
                return "时间范围错误，小时0-23，分钟0-59"  
        except ValueError:  
            return "时间格式错误，请输入数字 HH:MM"  
        final_value = tp  
    elif ctype == 'bool':  
        true_vals = {'开启', '开', 'true', '是', '1', 'on'}  
        false_vals = {'关闭', '关', 'false', '否', '0', 'off'}  
        if value_str.lower() in true_vals:  
            final_value = True  
        elif value_str.lower() in false_vals:  
            final_value = False  
        else:  
            return "请输入: 开启 或 关闭"  
    elif ctype in ('multi', 'multi_search'):  
        vals = [p.strip() for p in value_str.replace('，', ',').split(',')]  
        final_value = []  
        for p in vals:  
            matched_c = None  
            for c in candidates:  
                if str(target_config.candidate_display(c)) == p:  
                    matched_c = c  
                    break  
            if matched_c is None:  
                for c in candidates:  
                    if str(c) == p:  
                        matched_c = c  
                        break  
            if matched_c is not None:  
                final_value.append(matched_c)  
            else:  
                displays = [str(target_config.candidate_display(c)) for c in candidates[:20]]  
                return f"值【{p}】不在候选范围\n可选: {', '.join(displays)}"  
    elif ctype == 'int':  
        try:  
            num = int(value_str)  
        except ValueError:  
            return f"请输入整数，可选: {', '.join(str(c) for c in candidates[:30])}"  
        if candidates and num not in candidates:  
            return f"值 {num} 不在可选范围\n可选: {', '.join(str(c) for c in candidates[:30])}"  
        final_value = num  
    elif ctype == 'single':  
        for c in candidates:  
            if str(target_config.candidate_display(c)) == value_str:  
                final_value = c  
                break  
        if final_value is None:  
            for c in candidates:  
                if str(c) == value_str:  
                    final_value = c  
                    break  
        if final_value is None and candidates:  
            try:  
                converted = type(candidates[0])(value_str)  
                if converted in candidates:  
                    final_value = converted  
            except (ValueError, TypeError):  
                pass  
        if final_value is None:  
            displays = [str(target_config.candidate_display(c)) for c in candidates[:20]]  
            return f"值【{value_str}】不在候选范围\n可选: {', '.join(displays)}"  
    else:  
        final_value = value_str  
  
    if final_value is None:  
        return "值解析失败"  
  
    acc.data.config[target_config.key] = final_value  
  
    if isinstance(final_value, list):  
        if ctype == 'time':  
            display_val = f"{final_value[0]}:{final_value[1]}"  
        else:  
            display_val = ', '.join(str(target_config.candidate_display(v)) for v in final_value)  
    else:  
        display_val = str(target_config.candidate_display(final_value))  
  
    return f"【{alias}】{target_module.name}\n{target_config.desc}: {display_val}"  
  
  
@sv.on_prefix(f"{prefix}定时设置")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account_iter(_cron_set_apply)  
async def cron_set_config(botev: BotEvent, acc: Account):  
    msg = await botev.message()  
    if not msg:  
        await botev.finish(  
            f"格式：\n"  
            f"  {prefix}定时设置 任务序号          查看选项\n"  
            f"  {prefix}定时设置 任务序号 选项序号      查看可选值\n"  
            f"  {prefix}定时设置 任务序号 选项序号 值    设置\n"  
            f"发送 {prefix}定时面板 查看任务序号"  
        )  
    await botev.send(await _cron_set_apply(acc, msg))
    
@sv.on_prefix(f"{prefix}查任务")  
@wrap_hoshino_event  
@wrap_accountmgr  
@wrap_account  
async def check_daily_quest_mission(botev: BotEvent, acc: Account):  
    await botev.send("请稍等")  
    from .autopcr.model.enums import eMissionStatusType  
  
    async def check_one(acc: Account) -> list:  
        alias = escape(acc.alias)  
        client = acc.client  
        activated = False  
        try:  
            await client.activate()   # 加载本地缓存的 datamgr  
            activated = True  
            missions = client.data.missions  
        except Exception:  
            logger.exception(f"{alias} 查任务失败")  
            return [alias, "#警告", "查询失败"]  
        finally:  
            if activated:  
                client.deactivate()   # 释放槽位并把 data 写回缓存  
  
        if missions is None:  
            return [alias, "#警告", "无缓存数据"]  
  
        m = next((m for m in missions if m.mission_id == 11001050), None)  
        if m is None or m.mission_status == eMissionStatusType.NoClear:  
            return [alias, "#警告", f"未完成（{m.clear_num if m else 0}/20）"]  
        return [alias, "#成功", "已完成"]  
  
    if isinstance(acc, AccountBatch):  
        content = []  
        for alias in acc.enable_account:  
            try:  
                async with acc._parent.load(alias) as sub:  
                    content.append(await check_one(sub))  
            except Exception:  
                logger.exception(f"{alias} 查任务失败")  
                content.append([escape(alias), "#警告", "查询失败"])  
    else:  
        content = [await check_one(acc)]  
  
    if not content:  
        await botev.finish("没有可查询的账号")  
  
    img = await drawer.draw(["昵称", "状态", "通关关卡20次任务"], content)  
    await botev.finish(outp_b64(img))
    
@register_tool("完成职能券任务", "role_mission_get")
async def role_mission_get(botev: BotEvent):
    await botev.send("请稍等")
    return {}    
    
@sv.on_prefix(f"{prefix}查斗技场")
@wrap_hoshino_event
@wrap_accountmgr
@wrap_account
async def check_arena_mission(botev: BotEvent, acc: Account):
    from .autopcr.model.requests import DomeMissionIndexRequest
    from .autopcr.model.enums import eMissionStatusType

    await botev.send("请稍等，正在查询斗技场...")

    async def check_one(a: Account) -> list:
        alias = escape(a.alias)
        client = a.client
        activated = False
        try:
            await client.activate()
            activated = True
            resp = await client.request(DomeMissionIndexRequest())
        except Exception:
            logger.exception(f"{alias} 查斗技场失败")
            return [alias, "#警告", "查询失败"]
        finally:
            if activated:
                client.deactivate()

        missions = getattr(resp, 'missions', None) or []
        if not missions:
            return [alias, "#警告", "无斗技场数据"]

        total = len(missions)
        completed = sum(
            1 for m in missions
            if m.mission_status != eMissionStatusType.NoClear
        )
        current_stars = missions[0].clear_num or 0

        if completed == total:
            return [alias, "#成功", f"已完成（{completed}/{total}，★{current_stars}）"]
        else:
            return [alias, "#警告", f"未完成（{completed}/{total}，★{current_stars}）"]

    if isinstance(acc, AccountBatch):
        content = []
        for alias in acc.enable_account:
            try:
                async with acc._parent.load(alias) as sub:
                    content.append(await check_one(sub))
            except Exception:
                logger.exception(f"{alias} 查斗技场失败")
                content.append([escape(alias), "#警告", "查询失败"])
    else:
        content = [await check_one(acc)]

    if not content:
        await botev.finish("没有可查询的账号")

    img = await drawer.draw(["昵称", "状态", "斗技场进度"], content)
    await botev.finish(outp_b64(img))
# @register_tool("获取导入", "get_library_import_data")
# async def get_library_import(botev: BotEvent):
    # return {}

@sv.on_prefix(f"{prefix}踢人", f"{prefix}踢除", f"{prefix}移除成员", f"{prefix}移除人员")
@wrap_hoshino_event
@wrap_accountmgr
@wrap_account
async def kick_clan_member(botev: BotEvent, acc: Account):
    # 踢人为管理操作，需要群管理权限（ADMIN），不需要超管
    if not await botev.is_admin():
        await botev.finish("仅管理员可以踢人")

    # 踢人只针对单个会长账号，不支持“所有/批量”
    if isinstance(acc, AccountBatch):
        await botev.finish("踢人请指定单个会长账号昵称，不要使用 所有/批量")

    msg = await botev.message()
    pcrid = msg[0] if msg else ""
    if not pcrid:
        await botev.finish(f"格式：{prefix}踢人 [账号昵称] <玩家UID>，如：{prefix}踢人 1234567890123")
    if not pcrid.isdigit():
        await botev.finish(f"玩家UID必须是数字：{pcrid}")

    alias = escape(acc.alias)
    client = acc.client
    activated = False
    result = ""
    try:
        await client.activate()
        activated = True
        from .autopcr.core.pcrclient import eLoginStatus
        if client.logged == eLoginStatus.NOT_LOGGED or not client.data.ready:
            await client.login()
        _ok, result = await client.clan_kick_member(int(pcrid))
    except Exception as e:
        logger.exception(f"{alias} 踢人失败")
        result = f"踢人失败：{e}"
    finally:
        if activated:
            client.deactivate()

    await botev.finish(f"【{alias}】{result}")

@sv.on_prefix(f"{prefix}公会成员", f"{prefix}公会列表", f"{prefix}成员列表", f"{prefix}查看公会")
@wrap_hoshino_event
@wrap_accountmgr
@wrap_account
async def list_clan_members(botev: BotEvent, acc: Account):
    from .autopcr.core.pcrclient import eLoginStatus

    ROLE_NAME = {40: "会长", 30: "副会长", 0: "成员"}

    async def query_one(a: Account) -> Tuple[str, str, list]:
        alias = escape(a.alias)
        client = a.client
        activated = False
        try:
            await client.activate()
            activated = True
            if client.logged == eLoginStatus.NOT_LOGGED or not client.data.ready:
                await client.login()
            clan_name, members = await client.get_clan_members()
        except Exception:
            logger.exception(f"{alias} 查询公会成员失败")
            return alias, "", []
        finally:
            if activated:
                client.deactivate()

        rows = []
        for viewer_id, name, level, role in members:
            role_val = int(role) if role is not None else 0
            rows.append([escape(name or ""), str(viewer_id), str(level or ""), ROLE_NAME.get(role_val, "成员")])
        return alias, clan_name or "", rows

    if isinstance(acc, AccountBatch):
        content = []
        for alias in acc.enable_account:
            try:
                async with acc._parent.load(alias) as sub:
                    sub_alias, clan_name, rows = await query_one(sub)
            except Exception:
                logger.exception(f"{alias} 查询公会成员失败")
                sub_alias, clan_name, rows = alias, "", []
            if rows:
                title = f"【{escape(sub_alias)}】{clan_name}".strip()
                content.append([title, "", "", ""])
                content += rows
            else:
                content.append([escape(sub_alias), "#警告", "查询失败或无成员", ""])
    else:
        sub_alias, clan_name, rows = await query_one(acc)
        if rows:
            content = [[f"【{clan_name}】", "", "", ""]] + rows if clan_name else rows
        else:
            content = [[escape(sub_alias), "#警告", "查询失败或无成员", ""]]

    if not content:
        await botev.finish("没有可查询的账号")

    img = await drawer.draw(["昵称", "UID", "等级", "职位"], content)
    await botev.finish(outp_b64(img))

@register_tool("职阶计算", "role_mastery_calculation")
async def role_mastery_calculation_config(botev: BotEvent):
    msg = await botev.message()
    targets = " ".join(msg)
    del msg[:]
    if not targets:
        await botev.finish("请提供职阶要求，例如：#职阶计算 攻击型-4-4.2 治疗型-所有-4.2")
    return {
        "role_mastery_targets": targets,
    }