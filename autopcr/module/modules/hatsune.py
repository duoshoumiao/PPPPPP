from typing import List, Set
from ..modulebase import *
from ..config import *
from ...core.pcrclient import pcrclient
from ...model.error import *
from ...db.database import db
from ...model.enums import *

def get_event_name(event_id: int) -> str:
    return db.get_event_name(event_id)

async def prepare_event_quest(client: pcrclient, event_id: int):
    await client.get_event_top(event_id)
    await client.get_event_quest_top(event_id)

def mre_boss_quests(event_id: int) -> List[int]:
    """联动讨伐活动的首领关卡（按难度升序），对应 mre/quest_data。"""
    return [quest.quest_id for quest in db.get_mre_quests(event_id)]

@conditional_not_execution("hatsune_h_sweep_not_run_time", ["n3", "n4及以上"])
@multichoice("hatsune_h_sweep_quest", "扫荡关卡", [1,2,3,4,5], [1,2,3,4,5])
@ActiveHatsuneListConfig("hatsune_h_sweep_not_event", "不扫荡活动", [])
@description('扫荡关卡选项仅对旧活动生效，新活动默认全刷')
@name('扫荡活动h本')
@default(False)
@tag_stamina_consume
class hatsune_h_sweep(Module):
    async def do_task(self, client: pcrclient):
        area: List[int] = self.get_config('hatsune_h_sweep_quest')
        not_sweep_hatsune_id: Set[int] = set(self.get_config('hatsune_h_sweep_not_event'))
        is_error = False
        is_abort = False
        abort_reasons = []
        do_sweep = False
        event_active = False
        for event in db.get_active_event():
            event_active = True
            event_id = db.get_event_id(event)
            event_name = get_event_name(event_id)
            self._log(f"{event_id}:{event_name}：")
            if event_id in not_sweep_hatsune_id:
                self._log(f"不扫荡h本")
                continue
            if db.is_mre_event(event_id):
                # 联动讨伐活动没有 h 本，首领战由 mre 专用模块处理
                self._log(f"联动讨伐活动，跳过h本扫荡")
                continue
            await prepare_event_quest(client, event_id)
            if db.is_seven_event(event_id):
                quests = db.get_event_hard_quests(event_id)
            else:
                quests = []
                for i in area:
                    quest_id = db.get_event_hard_quest(event_id, i)
                    if not quest_id:
                        self._log(f"h本{i}不存在")
                        continue
                    quests.append(quest_id)

            for quest_id in quests:
                try:
                    reward, clear_count, no_stamina = await client.quest_skip_aware(quest_id, 3, False, True)
                    if clear_count:
                        do_sweep = True
                        self._log(f"{quest_id}: 扫荡{clear_count}次")
                    if no_stamina:
                        self._log(f"{quest_id}: 刷取{db.get_quest_name(quest_id)}体力不足")
                        break

                except SkipError as e:
                    self._log(f"{quest_id}: {str(e)}")
                except AbortError as e:
                    is_abort = True
                    self._log(f"{quest_id}: {str(e)}")
                    abort_reasons.append(f"{event_name} {db.get_quest_name(quest_id)}: {e}")
                    break
                except Exception as e: 
                    is_error = True
                    self._log(f"{quest_id}: {str(e)}")
                    break
        if not event_active: raise SkipError("当前无进行中的活动")
        if is_error: raise ValueError()
        if is_abort: raise AbortError('；'.join(abort_reasons))
        if not do_sweep: raise SkipError()

@name('扫荡活动vh本boss')
@default(True)
class hatsune_vhboss_sweep(Module):
    async def do_task(self, client: pcrclient):
        is_error = False
        is_abort = False
        is_skip = True
        event_active = False
        for event in db.get_active_hatsune():
            event_active = True
            event_name = db.event_name[event.event_id]
            self._log(f"{event.event_id}:{event_name}：")

            resp = await client.get_hatsune_top(event.event_id)
            ticket = resp.boss_ticket_info.stock

            vhboss_id = event.event_id * 100 + 3
            times = min(1, ticket // db.hatsune_boss[vhboss_id].use_ticket_num)

            boss_info = {boss.boss_id: boss for boss in resp.boss_battle_info}

            try: 
                if not boss_info[vhboss_id].is_unlocked:
                    raise AbortError(f"vh本boss未解锁")
                if not boss_info[vhboss_id].kill_num:
                    raise AbortError(f"vh本boss未首通")
                if boss_info[vhboss_id].daily_kill_count:
                    raise SkipError(f"今日vh本boss已扫荡")
                if times <= 0:
                    raise AbortError(f"当前{ticket}张，boss券不足")

                if boss_info[vhboss_id].oneblow_kill_count < db.hatsune_boss[vhboss_id].oneblow_count_of_skip_condition:
                    raise AbortError(f"vh本boss一刀击杀次数{boss_info[vhboss_id].oneblow_kill_count}<{db.hatsune_boss[vhboss_id].oneblow_count_of_skip_condition}，无法扫荡")
                resp = await client.hatsune_boss_skip(event.event_id, vhboss_id, times, ticket)
                is_skip = False
                self._log(f"当前{ticket}张，vh本boss扫荡{times}次")
            except SkipError as e:
                self._log(f"{str(e)}")
            except AbortError as e:
                is_abort = True
                self._log(f"{str(e)}")
            except Exception as e: 
                is_error = True
                self._log(f"{str(e)}")
        if not event_active: raise SkipError("当前无进行中的活动")
        if is_error: raise ValueError("")
        if is_abort: raise AbortError("")
        if is_skip: raise SkipError("")

@multichoice("hatsune_hboss_strategy", "扫荡策略", ["保留未来vh","保留sp"], ["保留未来vh","保留sp"])
@description('vh保留30，sp保留90，若无通关则会保留')
@name('扫荡活动h本boss')
@default(True)
class hatsune_hboss_sweep(Module):
    async def do_task(self, client: pcrclient):
        strategy: List[str] = self.get_config('hatsune_hboss_strategy')
        future_vh: bool = "保留未来vh" in strategy
        today_sp: bool = "保留sp" in strategy
        is_error = False
        is_abort = False
        is_skip = True
        event_active = False
        for event in db.get_active_hatsune():
            event_active = True
            event_name = db.event_name[event.event_id]
            self._log(f"{event.event_id}:{event_name}：")

            resp = await client.get_hatsune_top(event.event_id)
            ticket = resp.boss_ticket_info.stock

            hboss_id = event.event_id * 100 + 2
            spboss_id = event.event_id * 100 + 4
            times = ticket // db.hatsune_boss[hboss_id].use_ticket_num

            boss_info = {boss.boss_id: boss for boss in resp.boss_battle_info}

            try: 
                if not boss_info[hboss_id].is_unlocked:
                    raise AbortError(f"h本boss未解锁")
                if not boss_info[hboss_id].kill_num:
                    raise AbortError(f"h本boss未首通")
                if today_sp and not boss_info[spboss_id].kill_num:
                    self._log("sp未通关，保留90张")
                    times -= 3
                if future_vh:
                    left_day = (db.get_start_time(db.parse_time(event.end_time)) - db.get_today_start_time()).days
                    self._log(f"距离活动结束还有{left_day}天，保留{left_day * 30}张")
                    times -= left_day

                if times <= 0:
                    raise SkipError(f"当前{ticket}张，boss券不足")

                if boss_info[hboss_id].oneblow_kill_count < db.hatsune_boss[hboss_id].oneblow_count_of_skip_condition:
                    raise AbortError(f"h本boss一刀击杀次数{boss_info[hboss_id].oneblow_kill_count}<{db.hatsune_boss[hboss_id].oneblow_count_of_skip_condition}，无法扫荡")
                resp = await client.hatsune_boss_skip(event.event_id, hboss_id, times, ticket)
                is_skip = False
                self._log(f"当前{ticket}张，h本boss扫荡{times}次")
            except SkipError as e:
                self._log(f"{str(e)}")
            except AbortError as e:
                is_abort = True
                self._log(f"{str(e)}")
            except Exception as e: 
                is_error = True
                self._log(f"{str(e)}")
        if not event_active: raise SkipError("当前无进行中的活动")
        if is_error: raise ValueError("")
        if is_abort: raise AbortError("")
        if is_skip: raise SkipError("")

@description('联动讨伐活动（mre）首领扫荡，只扫高难，不消耗体力')
@name('扫荡联动讨伐boss')
@default(True)
class mre_boss_sweep(Module):
    # 联动讨伐只用讨伐券挑战，不消耗体力；固定只扫高难（difficulty=3）
    DIFFICULTY_VERY_HARD = 3

    async def do_task(self, client: pcrclient):
        is_error = False
        is_abort = False
        is_skip = True
        event_active = False

        for event in db.get_active_mre():
            event_active = True
            event_id = event.mre_id
            event_name = get_event_name(event_id)
            self._log(f"{event_id}:{event_name}：")

            boss_ticket_id = event.boss_ticket_id

            try:
                quests = [quest for quest in db.get_mre_quests(event_id)
                          if quest.difficulty == self.DIFFICULTY_VERY_HARD]
                if not quests:
                    raise SkipError("该活动没有高难首领关卡")

                quest = quests[0]

                # 必须先进入活动（mre/top）：讨伐券库存随 top 的 boss_ticket_info 下发，
                # 由 MreTopResponse 的 handler 回写库存，之后读到的票数才是最新的。
                top = await client.get_mre_top(event_id)

                ticket_info = top.boss_ticket_info
                if ticket_info is not None and ticket_info.stock is not None:
                    ticket = ticket_info.stock
                else:
                    # 兜底：服务器没下发票据字段时退回本地库存
                    ticket = client.data.get_inventory((eInventoryType.Item, boss_ticket_id))
                if ticket <= 0:
                    raise SkipError(f"当前讨伐券{ticket}张，不足")

                boss_info = {info.quest_id: info for info in (top.boss_info_list or [])}

                # mre 的跳过要求该难度已首通：best_damage 为 0 说明还没打过
                info = boss_info.get(quest.quest_id)
                if info is not None and not info.best_damage:
                    raise AbortError(f"{quest.name}(高难)尚未通关，无法扫荡")

                resp = await client.mre_battle_skip(event_id, quest.quest_id, ticket, ticket)
                is_skip = False
                self._log(f"{quest.quest_id}: {quest.name}(高难) 扫荡{ticket}次")
                if resp.clear_reward_list:
                    reward = await client.serialize_reward_summary(resp.clear_reward_list)
                    self._log(f"获得了:\n" + reward)
            except SkipError as e:
                self._log(f"{str(e)}")
            except AbortError as e:
                is_abort = True
                self._log(f"{str(e)}")
            except Exception as e:
                is_error = True
                self._log(f"{str(e)}")

        if not event_active: raise SkipError("当前无进行中的联动讨伐活动")
        if is_error: raise ValueError("")
        if is_abort: raise AbortError("")
        if is_skip: raise SkipError("")

# @singlechoice("hatsune_gacha_strategy", "兑换策略", "全部兑换", ["全部兑换"])
@description('自动兑换')
@name('讨伐证交换')
@default(True)
class hatsune_gacha_exchange(Module):
    async def do_task(self, client: pcrclient):
        # early_stop = False if self.get_config('hatsune_gacha_strategy') == "全部兑换" else True
        early_stop = False
        event_active = False
        do_exchange = False

        for event in db.get_open_event():
            event_active = True
            event_id = db.get_event_id(event)
            event_name = get_event_name(event_id)
            self._log(f"{event_id}:{event_name}：")

            await client.get_event_top(event_id)
            exchange_ticket_id = db.get_event_gacha_ticket_id(event_id)
            res = await client.get_event_gacha_index(event_id)
            box_item = {item.box_set_id: item for item in res.event_gacha_info.box_set_list}
            ticket = client.data.get_inventory((eInventoryType.Item, exchange_ticket_id))
            if db.is_mre_event(event_id):
                # 联动讨伐抽卡：一次最多 3000 次批量抽取，轮次重置与 hatsune 一致
                do_exchange = True
                while ticket > 0:
                    if res.event_gacha_info.gacha_step >= 6:
                        exchange_times = min(
                            client.data.settings.loop_box_multi_gacha_count,
                            ticket
                        )
                        self._log(f"当前处于第六轮及以上，一键交换{exchange_times}次")
                        await client.mre_gacha_exec_multiple(event_id, exchange_times, ticket)
                        ticket -= exchange_times
                    else:
                        target_done = len([item.reward_id for item in box_item.values() if item.reset_target and item.remain_inbox_count]) == 0
                        remain_cnt = sum(item.remain_inbox_count for item in box_item.values())
                        if remain_cnt == 0 or (target_done and res.event_gacha_info.gacha_step <= 2 and early_stop):
                            self._log(f"已达成重置条件，重置交换轮数")
                            res = await client.mre_gacha_reset(event_id, res.event_gacha_info.gacha_step)
                            box_item = {item.box_set_id: item for item in res.event_gacha_info.box_set_list}
                            continue
                        exchange_times = min(100, ticket, remain_cnt)
                        self._log(f"当前处于第{res.event_gacha_info.gacha_step}轮，交换{exchange_times}次")
                        resp = await client.mre_gacha_exec(event_id, exchange_times, ticket)
                        ticket -= exchange_times
                        for item in resp.draw_result:
                            if item.box_set_id in box_item:
                                box_item[item.box_set_id].remain_inbox_count -= item.hit_reward_count
                    res = await client.mre_gacha_index(event_id)
                self._log(f"已交换至" + (f"第{res.event_gacha_info.gacha_step}轮" if res.event_gacha_info.gacha_step < 6 else "第六轮及以上"))
                client.data.set_inventory((eInventoryType.Item, exchange_ticket_id), ticket)
                continue
            if db.is_seven_event(event_id):  
                if ticket == 0:  
                    self._log(f"无讨伐证，停止交换")  
                    continue  
                do_exchange = True  
                self._log(f"当前{ticket}张，执行seven讨伐证交换")  
                while ticket > 0:  
                    exchange_times = min(3000, ticket)  
                    await client.exec_event_gacha(event.event_id, exchange_times, ticket)  
                    ticket -= exchange_times  
                res = await client.get_event_gacha_index(event.event_id)  
                self._log(f"已交换至" + (f"第{res.event_gacha_info.gacha_step}轮" if res.event_gacha_info.gacha_step < 6 else "第六轮及以上"))  
                client.data.set_inventory((eInventoryType.Item, exchange_ticket_id), ticket)  
                continue
                res = await client.get_event_gacha_index(event.event_id)
                self._log(f"已交换至" + (f"第{res.event_gacha_info.gacha_step}轮" if res.event_gacha_info.gacha_step < 6 else "第六轮及以上"))
                client.data.set_inventory((eInventoryType.Item, exchange_ticket_id), ticket)
                continue
            while(True):
                if ticket == 0:
                    self._log(f"无讨伐证，停止交换")
                    break
                if res.event_gacha_info.gacha_step >= 6:
                    exchange_times = min(
                        client.data.settings.loop_box_multi_gacha_count,
                        ticket
                    )
                    self._log(f"当前处于第六轮及以上，一键交换{exchange_times}次")
                    do_exchange = True
                    await client.exec_event_gacha(event.event_id, exchange_times, ticket, 1)
                    ticket -= exchange_times
                else:
                    target_done = len([item.reward_id for item in box_item.values() if item.reset_target and item.remain_inbox_count]) == 0
                    remain_cnt = sum(item.remain_inbox_count for item in box_item.values())
                    if remain_cnt == 0 or (target_done and res.event_gacha_info.gacha_step <= 2 and early_stop):
                        self._log(f"已达成重置条件，重置交换轮数")
                        res = await client.reset_event_gacha(event.event_id, res.event_gacha_info.gacha_step)
                        box_item = {item.box_set_id: item for item in res.event_gacha_info.box_set_list}
                        continue
                    exchange_times = min(100, ticket, remain_cnt)
                    self._log(f"当前处于第{res.event_gacha_info.gacha_step}轮，交换{exchange_times}次")
                    do_exchange = True
                    resp = await client.exec_event_gacha(event.event_id, exchange_times, ticket)
                    ticket -= exchange_times
                    for item in resp.draw_result:
                        box_item[item.box_set_id].remain_inbox_count -= item.hit_reward_count
            self._log(f"已交换至" + (f"第{res.event_gacha_info.gacha_step}轮" if res.event_gacha_info.gacha_step < 6 else "第六轮及以上"))
            client.data.set_inventory((eInventoryType.Item, exchange_ticket_id), ticket)

        if not event_active:
            raise SkipError("当前无可进入的活动")

        if not do_exchange:
            raise SkipError()

class hatsune_mission_accept_base(Module):
    async def do_task(self, client: pcrclient):
        is_error = False
        is_abort = False
        is_skip = True
        event_active = False
        for event in db.get_active_event():
            event_active = True
            event_id = db.get_event_id(event)
            event_name = get_event_name(event_id)
            self._log(f"{event_id}:{event_name}：")

            try:
                await client.get_event_top(event_id)
                resp = await client.event_mission_index(event_id)
                missions = [mission for mission in resp.missions if mission.mission_status == eMissionStatusType.EnableReceive]
                if not missions:
                    raise SkipError("没有可领取的任务奖励")

                is_skip = False
                if db.is_mre_event(event_id):
                    res = await client.mre_mission_accept(event_id, [mission.mission_id for mission in missions])
                    reward = await client.serialize_reward_summary(res.reward_list)
                    self._log(f"领取了任务奖励，获得了:\n" + reward)
                elif db.is_seven_event(event_id):
                    types = sorted(set(db.get_seven_mission_type(event_id, mission) for mission in missions))
                    for type in types:
                        res = await client.event_mission_receive(event_id, type)
                        reward = await client.serialize_reward_summary(res.rewards)
                        self._log(f"领取了任务奖励，获得了:\n" + reward)
                else:
                    types = sorted(set(mission.mission_id // 10000000 - 5 for mission in missions))
                    for type in types:
                        res = await client.event_mission_receive(event_id, type)
                        reward = await client.serialize_reward_summary(res.rewards)
                        self._log(f"领取了任务奖励，获得了:\n" + reward)
            except SkipError as e:
                self._log(f"{str(e)}")
            except AbortError as e:
                is_abort = True
                self._log(f"{str(e)}")
            except Exception as e:
                is_error = True
                self._log(f"{str(e)}")

        if not event_active: raise SkipError("当前无进行中的活动")
        if is_error: raise ValueError("")
        if is_abort: raise AbortError("")
        if is_skip: raise SkipError("")

@description('讨伐证兑换前领取奖励')
@name('领取活动任务奖励1')
@default(True)
class hatsune_mission_accept1(hatsune_mission_accept_base):
    pass

@description('讨伐证兑换后领取奖励')
@name('领取活动任务奖励2')
@default(True)
class hatsune_mission_accept2(hatsune_mission_accept_base):
    pass

@singlechoice("hatsune_normal_sweep_quest", "刷取图", 15, [5, 10, 15, 20, 25])
@ActiveHatsuneChoiceConfig("hatsune_normal_sweep_event", "刷取活动", "")
@description('剩余体力全部刷活动图')
@name('全刷活动普图')
@default(False)
@tag_stamina_consume
class all_in_hatsune(Module):
    async def do_task(self, client: pcrclient):
        quest = 0
        sweep_hatsune_id = self.get_config('hatsune_normal_sweep_event')
        target_normal_index = int(self.get_config('hatsune_normal_sweep_quest'))
        event_found = False

        for event in db.get_active_event():
            event_id = db.get_event_id(event)
            if event_id != sweep_hatsune_id:
                continue
            if db.is_mre_event(event_id):
                raise AbortError(f"{get_event_name(event_id)}是联动讨伐活动，没有普通关卡可刷")

            event_found = True
            quest = db.get_event_normal_quest(event_id, target_normal_index)
            if not quest:
                raise AbortError(f"{get_event_name(event_id)}没有第{target_normal_index}个普图")

            await prepare_event_quest(client, event_id)

            break

        if not event_found:
            raise SkipError("当前无进行中的活动")
        
        event_name = get_event_name(sweep_hatsune_id)
        self._log(f"刷取{event_name}活动")

        count = 0
        while True:
            try:
                reward, clear_count, no_stamina = await client.quest_skip_aware(quest, 12)
                count += clear_count
                if no_stamina:
                    break
            except SkipError as e:
                pass
            except AbortError as e:
                self._log(f"{str(e)}")
                raise AbortError("")

        remain = client.data.stamina // db.quest_info[quest].stamina

        if remain: 
            reward, clear_count, no_stamina = await client.quest_skip_aware(quest, remain)
            count += clear_count

        if count:
            self._log(f"已刷{quest}图{count}次")
        else:
            raise SkipError("体力不足")