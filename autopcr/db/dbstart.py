import glob, os, time

from ..sdk.sdkclients import bsdkclient
from ..core.sdkclient import account, platform
from ..core.apiclient import apiclient
from ..model.sdkrequests import SourceIniGetMaintenanceStatusRequest
from ..constants import CACHE_DIR
from ..core.datamgr import datamgr
from .dbmgr import dbmgr
from ..util import aiorequests
from ..util.logger import instance as logger
import brotli

async def db_start():
    os.makedirs(os.path.join(CACHE_DIR, 'db'), exist_ok=True)
    # 按数值版本降序挑选第一个完整可用的库；坏库/半截库/未反哈希库直接跳过并隔离
    candidates = []
    for path in glob.glob(os.path.join(CACHE_DIR, "db", "*.db")):
        stem = os.path.basename(path).split('.')[0]
        if stem.isdigit():
            candidates.append((int(stem), path))
    candidates.sort(reverse=True)

    version = None
    for ver, path in candidates:
        ok, problems = dbmgr.verify_db(path)
        if ok:
            version = ver
            break
        logger.warning(f'db version {ver} 不可用 ({"; ".join(problems)})，跳过')
        badpath = f'{path}.bad.{int(time.time())}'
        try:
            os.replace(path, badpath)
        except OSError as e:
            logger.warning(f'隔离坏库 {path} 失败: {e}')

    if version is None:
        version = int(
                (await apiclient(bsdkclient(account("autopcr", "autopcr", platform.Android)))
                .request(SourceIniGetMaintenanceStatusRequest()))
                .manifest_ver
        )
        logger.info(f'无可用本地数据库，按远端版本 {version} 初始化')
    await datamgr.try_update_database(version)

async def do_update_database() -> int:
    info = f'https://redive.estertion.win/last_version_cn.json'

    rsp = await aiorequests.get(info, stream=True, timeout=20)
    version = (await rsp.json())['TruthVersion']

    url = f'https://redive.estertion.win/db/redive_cn.db.br'

    save_path = os.path.join(CACHE_DIR, "db", f"{version}.db")
    tmppath = f'{save_path}.{os.getpid()}.tmp'
    try:
        rsp = await aiorequests.get(url, headers={'Accept-Encoding': 'br'}, stream=True, timeout=20)
        if 200 == rsp.status_code:
            with open(tmppath, "wb") as f:
                f.write(brotli.decompress((await rsp.content)))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmppath, save_path)
        else:
            raise ValueError("下载失败")
    except Exception as e:
        raise e
    finally:
        if os.path.exists(tmppath):
            os.remove(tmppath)
    return int(version)
