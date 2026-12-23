import asyncio
from dataclasses import dataclass, field
from dataclasses_json import dataclass_json
from werkzeug.exceptions import Forbidden
from copy import copy

from ..core.sdkclient import account, platform
from .modulemgr import ModuleManager, TaskResult, ModuleResult, eResultStatus, TaskResultInfo, ModuleResultInfo, ResultInfo
import os, re, shutil
from typing import Any, Dict, Iterator, List, Tuple, Union
from ..constants import CACHE_DIR, CLAN_BATTLE_FORBID_PATH, CONFIG_PATH, OLD_CONFIG_PATH, RESULT_DIR, BSDK, CHANNEL_OPTION, SUPERUSER
from asyncio import Lock
import json
from copy import deepcopy
import hashlib
from ..db.database import db
import datetime
import traceback
from ..core.clientpool import instance as clientpool, PoolClientWrapper
from ..sdk.sdkclients import create
from ..util.logger import instance as logger

class AccountException(Exception):
    pass
class UserException(Exception):
    pass
class PermissionLimitedException(Forbidden):
    pass
class UserDisabledException(Forbidden):
    pass


# 黎明界积分查询的通行证列名，以及其数值解析
PASS_TICKET_COLUMN = "持有通行证"


def _parse_pass_ticket(value) -> int:
    """从「持有通行证」单元格取值解析出整数。

    表格里的值是 "12/99" 这种格式（持有数/上限），
    未解锁时是 "未解锁"，非数字一律当 0 处理。
    """
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return 0
    head = value.split('/')[0].strip()
    try:
        return int(head)
    except ValueError:
        return 0


def sort_by_pass_ticket(header: List, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按「持有通行证」数量从多到少排（多的在前）。

    只在表头确实含该列时生效；其它模块的表格原样返回，不受影响。
    数量相同时保持原有顺序（稳定排序），即账号名的字典序。
    """
    if not rows:
        return rows
    if PASS_TICKET_COLUMN not in (header or []):
        return rows
    # 稳定排序：key 取负数做降序，平局时保持原顺序
    return sorted(rows, key=lambda row: -_parse_pass_ticket(row.get(PASS_TICKET_COLUMN)))

@dataclass_json
@dataclass
class AccountData:
    username: str = ""
    password: str = ""
    channel: str = BSDK
    config: Dict[str, Any] = field(default_factory=dict)
    daily_result: List[TaskResultInfo] = field(default_factory=list)
    single_result: Dict[str, List[ModuleResultInfo]] = field(default_factory=dict)
    batch_accounts: List[str] = field(default_factory=list)

@dataclass_json
@dataclass
class UserData:
    password: str = ""
    default_account: str = ""
    clan: bool = False
    admin: bool = False
    disabled: bool = False
    # 别名 -> 真实账号名，让「日常报告 涯」这类用简称/显示名的调用也能找到账号
    alias_map: Dict[str, str] = field(default_factory=dict)
    # 网页端「显示名称」同步过来的映射，单独存一份，避免被网页覆盖掉手动设置的别名
    web_alias_map: Dict[str, str] = field(default_factory=dict)

BATCHINFO = "BATCH_RUNNER"

class Account(ModuleManager):
    _account_locks: Dict[str, Lock] = dict()

    def __init__(self, parent: 'AccountManager', qid: str, account: str, readonly: bool = False):
        self._filename = parent.path(account)
        self._lck = Account._account_locks.setdefault(self._filename, Lock())
        self._parent = parent
        self.readonly = readonly
        self._id = hashlib.md5(account.encode('utf-8')).hexdigest()

        #有修改
        if not os.path.exists(self._filename):  
            if account == BATCHINFO:  
                self._atomic_write(AccountData().to_json())
            else:
                raise AccountException("账号不存在")

        try:  
            with open(self._filename, 'r') as f:  
                content = f.read()  
            if not content.strip():  
                raise ValueError("空文件")  
            self.data: AccountData = AccountData.from_json(content)  
        except (json.JSONDecodeError, ValueError) as e:  
            logger.error(f"账号数据文件损坏/为空，跳过该账号: {self._filename} ({e})")  
            raise AccountException(f"账号数据文件损坏: {account}")  
        self.old_data: AccountData = deepcopy(self.data)

        self.qq = qid
        self.alias = account
        self.token = f"{self.qq}_{self.alias}"
        super().__init__(deepcopy(self.data.config))

    async def _do_aenter(self):
        if not self.readonly:
            logger.debug(f"Acquire lock {self._filename}")
            await self._lck.acquire()
            await super().__aenter__()
        return self

    async def __aenter__(self):
        return await self._do_aenter()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if not self.readonly:
            await super().__aexit__(exc_type, exc_val, exc_tb)
            if self.data != self.old_data:
                await self.save_data()
            self._lck.release()
            logger.debug(f"Release lock {self._filename}")

    def _atomic_write(self, content: str):  
        tmp = self._filename + ".tmp"  
        with open(tmp, 'w') as f:  
            f.write(content)  
            f.flush()  
            os.fsync(f.fileno())  
        os.replace(tmp, self._filename)  
  
    async def save_data(self):  
        self._atomic_write(self.data.to_json())

    async def push_result(self, result_list: List[Any], result: ResultInfo) -> List[Any]:
        while len(result_list) >= 12:
            result_list.pop().delete_result()
        return [result] + result_list

    async def save_daily_result(self, result: TaskResult, status: eResultStatus) -> TaskResultInfo:
        now = datetime.datetime.now()
        time_safe = db.format_time_safe(now)
        file = os.path.join(RESULT_DIR, f"{self.token}_daily_{time_safe}.json")

        item = TaskResultInfo(alias = self.alias, key=time_safe, path = file, time = db.format_time(now), status = status)
        item.save_result(result)
        self.data.daily_result = await self.push_result(self.data.daily_result, item)
        return item

    async def save_single_result(self, module: str, result: ModuleResult) -> ModuleResultInfo:
        now = datetime.datetime.now()
        time_safe = db.format_time_safe(now)
        file = os.path.join(RESULT_DIR, f"{self.token}_{module}_{time_safe}.json")

        item = ModuleResultInfo(alias = self.alias, key = time_safe, path = file, time = db.format_time(now), status = result.status)
        item.save_result(result)
        self.data.single_result[module] = await self.push_result(self.data.single_result.get(module, []), item)
        return item

    async def get_daily_result_from_id(self, id: int = 0) -> Union[None, TaskResult]:
        try:
            return self.data.daily_result[id].get_result()
        except Exception as e:
            logger.exception(e)
            return None

    async def get_single_result_from_id(self, module, id: int = 0) -> Union[None, ModuleResult]:
        try:
            return self.data.single_result[module][id].get_result()
        except Exception as e:
            logger.exception(e)
            return None

    async def get_daily_result_from_key(self, key: str) -> Union[None, TaskResult]:
        try: # 为何不用dict？因为先前就用的list，不好更改，以及结果数不多，直接遍历也无所谓
            result = next(filter(lambda x: x.key == key, self.data.daily_result))
            return result.get_result()
        except Exception as e:
            logger.exception(e)
            return None

    async def get_single_result_from_key(self, module, key: str) -> Union[None, ModuleResult]:
        try:
            result = next(filter(lambda x: x.key == key, self.data.single_result[module]))
            return result.get_result()
        except Exception as e:
            logger.exception(e)
            return None

    @property
    def id(self) -> str:
        return self._id

    @property
    def cache_id(self) -> str:
        """模块缓存用：QQ + 别名，避免不同 QQ 的相同别名共用一个缓存文件"""
        return hashlib.md5(f"{self.qq}_{self.alias}".encode('utf-8')).hexdigest()

    def get_cache_path(self, key: str) -> str:
        """返回按 QQ 隔离的模块缓存路径，首次使用时自动迁移旧版按别名命名的缓存"""
        base = os.path.join(CACHE_DIR, "modules", key)
        new_path = os.path.join(base, self.cache_id + ".json")
        legacy_path = os.path.join(base, self._id + ".json")
        if not os.path.exists(new_path) and os.path.exists(legacy_path):
            try:
                os.makedirs(base, exist_ok=True)
                shutil.copy2(legacy_path, new_path)
                logger.info(f"模块缓存已迁移: {legacy_path} -> {new_path}")
            except Exception:
                logger.exception(f"模块缓存迁移失败: {legacy_path} -> {new_path}")
        return new_path

    def get_last_daily_clean(self) -> TaskResultInfo:
        daily_result = self.get_daily_result_list()
        if daily_result:
            return daily_result[0]
        else:
            return TaskResultInfo()

    def get_daily_result_list(self) -> List[TaskResultInfo]:
        ret = self.data.daily_result
        return ret

    def get_single_result_list(self, module: str) -> List[ModuleResultInfo]:
        ret = self.data.single_result.get(module, [])
        return ret

    async def get_client(self) -> PoolClientWrapper:
        return await self.get_android_client()

    async def get_ios_client(self) -> PoolClientWrapper: # Header TODO
        client = await clientpool.get_client(create(self.data.channel, account(
            self.data.username,
            self.data.password,
            platform.IOS,
            self._parent.farmer
        )))
        return client

    async def get_android_client(self) -> PoolClientWrapper:
        client = await clientpool.get_client(create(self.data.channel, account(
            self.data.username,
            self.data.password,
            platform.Android,
            self._parent.farmer
        )))
        return client

    def generate_info(self):
        def _mask_str(mask_str: str) -> str:
            if not isinstance(mask_str, str):
                raise ValueError("Input must be a string")
            elif not mask_str:
                return ""
            else:
                return "*" * 7 + mask_str[-1]
        return {
            'alias': self.alias,
            'username': self.data.username,
            'password': 8 * "*" if self.data.password else "",
            'channel': self.data.channel,
            'channel_option': CHANNEL_OPTION,
            'area': super().generate_tab(clan = self._parent.secret.clan)
        }

    def generate_result_info(self):
        ret = {
            'name': self.alias,
            'daily_clean_time': self.get_last_daily_clean().to_dict(),
            'clan_forbid': self.is_clan_battle_forbidden() and not self._parent.secret.clan and not self._parent.is_admin()
            }
        return ret

    def generate_modules_info(self, key: str):
        info = super().generate_modules_info(key)
        return info

    def delete(self):
        self._parent.delete(self.alias)

    def is_clan_battle_forbidden(self):
        username = self.data.username.lower()
        return self._parent._parent.is_clan_battle_forbidden(username)

class AccountBatch(Account):
    def __init__(self, parent: 'AccountManager', qid: str, accounts: str = BATCHINFO, readonly: bool = False, force_use_all: bool = False):
        super().__init__(parent, qid, accounts, readonly)
        if force_use_all:
            self.enable_account = sorted(list(self._parent.accounts()))
        else:
            self.enable_account = sorted(set([x for x in self.data.batch_accounts]) & set(self._parent.accounts()))

    def generate_info(self):
        accounts = list(self.enable_account)
        all_accounts = sorted(list(self._parent.accounts()))
        return {
            'alias': self.alias,
            'batch_accounts': accounts,
            'all_accounts': all_accounts,
            'area': super().generate_tab(clan = self._parent.secret.clan, batch = True)
        }

    async def do_from_key(self, config: dict, key: str, isAdminCall: bool = False) -> List[ModuleResultInfo]:
        async def do_from_key_pre(alias: str):
            async with self._parent.load(alias) as acc:
                res = await acc.do_from_key(config, key, isAdminCall)
                return res

        loop = asyncio.get_event_loop()
        alias = []
        task = []
        for acc in self.enable_account:
            alias.append(acc)
            task.append(loop.create_task(do_from_key_pre(acc)))

        resps = await asyncio.gather(*task, return_exceptions=True)

        if resps:
            ret_list = [x.get_result() for x in resps]
            ret = copy(ret_list[0])
            ret.log = '\n'.join(f"==={name}===\n{x.log}" for name, x in zip(alias, ret_list) if x.log)
            ret.status = eResultStatus.ERROR if any(x.status == eResultStatus.ERROR for x in ret_list) else eResultStatus.WARNING if any(x.status == eResultStatus.WARNING for x in ret_list) else eResultStatus.SUCCESS
            if any(r.table.header for r in ret_list):
                ret.table.header = next(r.table.header for r in ret_list)
                ret.table.header = ["昵称", '状态'] + ret.table.header
                ret.table.data = [
                    {**d, '昵称': name, '状态': f"#{x.status.value}"}
                    for name, x in zip(alias, ret_list)
                    if x.table
                    for d in x.table.data
                ]
                # 黎明界积分查询：按「持有通行证」数量从多到少排
                ret.table.data = sort_by_pass_ticket(ret.table.header, ret.table.data)
            else:
                ret.table.header = ["昵称", "状态", "结果"]
                ret.table.data = [
                    {
                     '昵称': name, 
                     '状态': f"#{x.status.value}",
                     '结果': x.log
                    }
                    for name, x in zip(alias, ret_list)
                ]
            all = await self.save_single_result(key, ret)
            resps = [all] + resps
        self.data.single_result[key] = resps
        return resps

    async def do_daily(self):
        raise NotImplementedError
    async def do_task(self):
        raise NotImplementedError

class AccountManager:
    pathsyntax = re.compile(r'[^\\\|?*/#]{1,32}')
    _user_locks: Dict[str, Lock] = dict()

    def __init__(self, parent: 'UserManager', qid: str, readonly: bool = False):
        self.qid = qid
        self.root = parent.qid_path(qid)
        self._parent = parent
        self.readonly = readonly
        self._lck = AccountManager._user_locks.setdefault(self.root, Lock())
        
        with open(self.root + '/secret', 'r', encoding='utf-8-sig') as f:
            self.secret: UserData = UserData.from_json(f.read())
            self.old_secret = deepcopy(self.secret)

        self.secret.clan |= self.qid.startswith('g')

    async def __aenter__(self):
        if not self.readonly:
            await self._lck.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if not self.readonly:
            if self.secret != self.old_secret:
                self.save_secret()
            self._lck.release()

    @property
    def farmer(self) -> bool:
        return not self.secret.clan and self.account_count() > 10

    def create_account(self, account: str) -> Account:
        if not AccountManager.pathsyntax.fullmatch(account):
            raise AccountException(f'非法账户名{account}')
        if account in self.accounts():
            raise AccountException('账号已存在')
        with open(self.path(account), 'w') as f:
            f.write(AccountData().to_json())
        return self.load(account)

    def save_secret(self):
        with open(self.root + '/secret', 'w', encoding='utf-8') as f:
            f.write(self.secret.to_json())

    def set_default_account(self, account: str):
        if account and account not in self.accounts():
            raise AccountException('账号不存在')
        self.secret.default_account = account

    def set_password(self, password: str):
        self.secret.password = password

    def validate_password(self, password: str) -> bool:
        return self.secret.password == password

    def alias_map(self) -> Dict[str, str]:
        """可用的别名映射（别名 -> 账号名），自动过滤指向已删除账号的失效项；手动设置的优先"""
        accounts = set(self.accounts())
        ret: Dict[str, str] = {}
        for src in (self.secret.web_alias_map, self.secret.alias_map):
            for k, v in src.items():
                if v in accounts and k not in accounts and k != v:
                    ret[k] = v
        return ret

    def resolve_alias(self, name: str) -> str:
        """把别名解析成真实账号名，解析不到返回空串"""
        if not name:
            return ""
        return self.alias_map().get(name, "")

    def set_alias(self, alias: str, account: str) -> str:
        """添加/更新手动别名，返回提示文案"""
        if account not in self.accounts():
            raise AccountException(f"没有找到账号【{account}】")
        alias = (alias or '').strip()
        if not alias or len(alias) > 64:
            raise AccountException("别名长度不合法")
        if re.search(r'\s', alias):
            raise AccountException("别名不能包含空格")
        if alias in self.accounts():
            raise AccountException(f"【{alias}】本身就是账号名，不需要映射")
        old = self.secret.alias_map.get(alias, '')
        self.secret.alias_map[alias] = account
        if old and old != account:
            return f"✅ 别名【{alias}】已从【{old}】改为【{account}】"
        return f"✅ 已添加映射：【{alias}】->【{account}】"

    def remove_alias(self, alias: str) -> bool:
        """删除别名（手动和网页同步的都删），返回是否存在过"""
        removed = self.secret.alias_map.pop(alias, None) is not None
        removed = self.secret.web_alias_map.pop(alias, None) is not None or removed
        return removed

    def set_web_aliases(self, aliases: Dict[str, str]):
        """网页端显示名同步：整体覆盖网页来源的映射，非法/失效项直接丢弃"""
        accounts = set(self.accounts())
        cleaned: Dict[str, str] = {}
        for k, v in (aliases or {}).items():
            k, v = str(k).strip(), str(v).strip()
            if not k or len(k) > 64 or re.search(r'\s', k):
                continue
            if v in accounts and k not in accounts and k != v:
                cleaned[k] = v
        self.secret.web_alias_map = cleaned

    def load(self, account: str = "", readonly = False, force_use_all: bool = False) -> Account:
        if not AccountManager.pathsyntax.fullmatch(account):
            raise AccountException(f'非法账户名{account}')
        if account == BATCHINFO:
            return AccountBatch(self, self.qid, account, readonly = readonly, force_use_all = force_use_all)
        if not account:
            account = self.secret.default_account
        if not account and len(list(self.accounts())) == 1:
            account = list(self.accounts())[0]
        if not account:
            raise AccountException('No default account')
        return Account(self, self.qid, account, readonly)

    def path(self, account: str) -> str:
        return os.path.join(self.root, account + '.json')

    def delete(self, account: str): 
        if not AccountManager.pathsyntax.fullmatch(account):
            raise AccountException(f'非法账户名{account}')
        os.remove(self.path(account))
        # 账号删了，指向它的别名也一并清掉
        for amap in (self.secret.alias_map, self.secret.web_alias_map):
            for k in [k for k, v in amap.items() if v == account]:
                amap.pop(k, None)

    def delete_all_accounts(self):
        for account in self.accounts():
            self.delete(account)

    def delete_mgr(self):
        self._parent.delete(self.qid)

    @property
    def default_account(self) -> str:
        return self.secret.default_account

    def accounts(self) -> Iterator[str]:
        account_files = sorted(os.listdir(self.root))
        for fn in account_files:
            if fn.endswith('.json') and not fn.startswith(BATCHINFO):
                yield fn[:-5]

    def account_count(self) -> int:
        return sum(1 for _ in self.accounts())

    async def create_accounts_from_tsv(self, tsv: str) -> Tuple[bool, str]:
        acc = []
        ok = True
        exist_accounts = set(self.accounts())
        msg = []
        for line in tsv.splitlines():
            if not line:
                continue
            alias, username, password, *channel = line.split('\t')

            if not AccountManager.pathsyntax.fullmatch(alias):
                ok = False
                msg.append(f'非法昵称{alias}')
            if alias in exist_accounts:
                ok = False
                msg.append(f'昵称重复{alias}')
            channel = channel[0] if channel else BSDK
            if channel not in CHANNEL_OPTION:
                ok = False
                msg.append(f'未知服务器{channel}')

            exist_accounts.add(alias)
            acc.append((alias, username, password, channel))
        if not ok:
            return False, '\n'.join(msg)

        for alias, username, password, channel in acc:
            with open(self.path(alias), 'w') as f:
                f.write(AccountData(username = username, password = password, channel = channel).to_json())
        return True, f'成功导入{len(acc)}个账号'

    async def generate_info(self):
        accounts = []
        for account in self.accounts():
            async with self.load(account, readonly = True) as acc:
                accounts.append(acc.generate_result_info())
        return {
            'qq': self.qid,
            'default_account': self.default_account,
            'accounts': accounts,
            'clan': self.secret.clan
        }

    async def generate_role(self):
        return {
            'admin': self.is_admin(),
            'super_user': self.is_super_user()
        }

    def is_admin(self):
        return self.secret.admin or self.is_super_user()

    def is_super_user(self):
        return SUPERUSER == self.qid


class UserManager:
    pathsyntax = re.compile(r'g?\d{5,12}')

    def __init__(self, root: str):
        self.root = root
        self.clan_battle_forbidden = set()

        # 初始不存在root目录，创建一下
        os.makedirs(self.root, exist_ok=True)
        self.load_clan_battle_forbidden()

    def load_clan_battle_forbidden(self):
        if os.path.exists(CLAN_BATTLE_FORBID_PATH):
            with open(CLAN_BATTLE_FORBID_PATH, "r") as f:
                data = f.read().splitlines()
                self.clan_battle_forbidden = set([x.strip().lower() for x in data])

    def is_clan_battle_forbidden(self, username: str) -> bool:
        return username in self.clan_battle_forbidden

    def get_clan_battle_forbidden(self) -> List[str]:
        return list(self.clan_battle_forbidden)

    def set_clan_battle_forbidden(self, accs: List[str]):
        with open(CLAN_BATTLE_FORBID_PATH, "w") as f:
            f.write('\n'.join(accs))
        self.load_clan_battle_forbidden()

    def validate_password(self, qid: str, password: str) -> bool:
        try:
            if qid not in self.qids():
                return False
            return self.load(qid).validate_password(password)
        except Exception as e:
            logger.exception(e)
            return False

    def check_enabled(self, qid: str) -> bool:
        try:
            if qid not in self.qids():
                return False
            return not self.load(qid, readonly=True).secret.disabled
        except Exception as e:
            logger.exception(e)
            return False

    def qid_path(self, qid: str) -> str:
        return os.path.join(self.root, qid)

    def create(self, qid: str, password: str) -> AccountManager:
        if not UserManager.pathsyntax.fullmatch(qid):
            raise UserException('无效的QQ号')
        if qid in self.qids():
            raise UserException('QQ号已存在')
        os.makedirs(self.qid_path(qid))
        with open(self.qid_path(qid) + '/secret', 'w', encoding='utf-8') as f:
            f.write(UserData(password=password).to_json())
        self.shift_old_accounts(qid)
        logger.info(f"Create user {qid}")
        return AccountManager(self, qid)

    def shift_old_accounts(self, qid: str):
        import glob
        for config in glob.glob(os.path.join(OLD_CONFIG_PATH, "*.json")):
            ok = False
            with open(config, 'r') as f:
                data = json.load(f)
                if str(data.get('qq', '')) == qid:
                    ok = True
            if ok:
                os.rename(config, os.path.join(self.qid_path(qid), data['alian'] + '.json'))

    def load(self, qid: str, readonly: bool = False) -> AccountManager:
        if not UserManager.pathsyntax.fullmatch(qid):
            raise UserException('无效的QQ号')
        return AccountManager(self, qid, readonly)

    def delete(self, qid: str, account: str = ""):
        if not UserManager.pathsyntax.fullmatch(qid):
            raise AccountException('无效的QQ号')
        if account:
            self.load(qid).delete(account)
        else:
            shutil.rmtree(self.qid_path(qid))

    def qids(self) -> Iterator[str]:
        for fn in os.listdir(self.root):
            if os.path.isdir(os.path.join(self.root, fn)):
                yield fn

instance = UserManager(os.path.join(CONFIG_PATH))