import asyncio
from typing import Any
from asyncio import CancelledError

from msgspec import json as msgjson
from nonebot import get_bots, get_driver
from nonebot.log import logger
from nonebot.adapters import Bot
from websockets.exceptions import ConnectionClosedError
from websockets.asyncio.client import ClientConnection, connect

from .send import (
    send_gs,
    is_ban_packet,
    is_log_packet,
    is_kick_packet,
    is_delete_packet,
    handle_ban_packet,
    handle_log_packet,
    handle_kick_packet,
    handle_delete_packet,
)
from .config import gs_config
from .models import Message as GsMessage, MessageSend, MessageReceive
from .identity import resolve_bot

driver = get_driver()


def _pick_bots(msg: MessageSend) -> list[Bot]:
    bots = get_bots()
    if msg.bot_self_id and msg.bot_self_id in bots:
        return [bots[msg.bot_self_id]]
    if not msg.bot_self_id:
        found = resolve_bot(msg.bot_id, msg.bot_self_id)
        if found is not None:
            return [found]
    return []


class GsClient:
    _instance: "GsClient | None" = None
    is_alive: bool
    ws_url: str
    ws: ClientConnection
    msg_list: asyncio.Queue[MessageReceive]
    pending: set[asyncio.Task[Any]]

    @classmethod
    async def async_connect(cls) -> "GsClient":
        cfg = gs_config()
        self = GsClient()
        cls.is_alive = True
        cls.ws_url = f"ws://{cfg.gsuid_core_host}:{cfg.gsuid_core_port}/ws/{cfg.gsuid_core_botid}"
        if cfg.gsuid_core_ws_token:
            cls.ws_url += f"?token={cfg.gsuid_core_ws_token}"
        logger.info(f"Bot_ID: {cfg.gsuid_core_botid}连接至[gsuid-core]: {cls.ws_url}...")
        cls.ws = await connect(
            cls.ws_url,
            max_size=2**26,
            open_timeout=60,
            ping_timeout=60,
        )
        logger.success(f"与[gsuid-core]成功连接! Bot_ID: {cfg.gsuid_core_botid}")
        cls.msg_list = asyncio.Queue()
        cls.pending = set()
        return self

    def __new__(cls, *args: object, **kwargs: object) -> "GsClient":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    async def recv_msg(self) -> None:
        cfg = gs_config()
        try:
            await asyncio.sleep(5)
            async for message in self.ws:
                try:
                    msg = msgjson.decode(message, type=MessageSend)
                    logger.info(f"【接收】[gsuid-core]: {msg.bot_id} - {msg.target_type} - {msg.target_id}")
                    if is_log_packet(msg, cfg.gsuid_core_botid):
                        handle_log_packet(msg)
                        continue
                    bot_list = _pick_bots(msg)
                    if is_delete_packet(msg.content) or is_ban_packet(msg.content) or is_kick_packet(msg.content):
                        if not bot_list:
                            if msg.echo:
                                await self._send_recall_receipt(msg, "__send_error__:未找到匹配的 Bot 实例")
                            continue
                        ok = False
                        reason = ""
                        try:
                            for bot in bot_list:
                                if is_delete_packet(msg.content):
                                    ok, reason = await handle_delete_packet(bot, msg)
                                elif is_ban_packet(msg.content):
                                    ok, reason = await handle_ban_packet(bot, msg)
                                    if ok and msg.bot_id in {"qqgroup", "qqguild", "discord"}:
                                        await self._report_ban_meta(bot, msg)
                                else:
                                    ok, reason = await handle_kick_packet(bot, msg)
                        except Exception as exc:
                            ok = False
                            reason = str(exc) or type(exc).__name__
                        if msg.echo:
                            result_id = "ok" if ok else f"__send_error__:{reason or '执行失败'}"
                            await self._send_recall_receipt(msg, result_id)
                        continue
                    if not bot_list:
                        if msg.echo:
                            await self._send_recall_receipt(msg, None)
                        continue
                    recall_id: str | list[str] | None = None
                    try:
                        for bot in bot_list:
                            recall_id = await send_gs(bot, msg)
                    finally:
                        if msg.echo:
                            await self._send_recall_receipt(msg, recall_id)
                except Exception as exc:
                    logger.exception(exc)
        except CancelledError:
            logger.warning(f"与[gsuid-core]断开连接! Bot_ID: {cfg.gsuid_core_botid}")
        except KeyboardInterrupt:
            logger.warning(f"与[gsuid-core]断开连接! Bot_ID: {cfg.gsuid_core_botid}")
        except RuntimeError as exc:
            logger.error(exc)
        except ConnectionClosedError:
            for task in self.pending:
                task.cancel()
            logger.warning(f"与[gsuid-core]断开连接! Bot_ID: {cfg.gsuid_core_botid}")
            for _ in range(30):
                await asyncio.sleep(5)
                try:
                    await self.async_connect()
                    await self.start()
                    break
                except OSError:
                    logger.debug("自动连接core服务器失败...五秒后重新连接...")

    async def _input(self, msg: MessageReceive) -> None:
        await self.msg_list.put(msg)

    async def _report_ban_meta(self, bot: Bot, msg: MessageSend) -> None:
        if not msg.content or not isinstance(msg.content[0].data, dict):
            return
        raw = msg.content[0].data
        user_id = str(raw["user_id"]) if "user_id" in raw and raw["user_id"] is not None else ""
        group_id = str(raw["group_id"]) if "group_id" in raw and raw["group_id"] is not None else ""
        raw_dur = raw["duration"] if "duration" in raw else 0
        if isinstance(raw_dur, bool):
            dur = 0
        elif isinstance(raw_dur, int):
            dur = raw_dur
        elif isinstance(raw_dur, str) and raw_dur.isdigit():
            dur = int(raw_dur)
        else:
            dur = 0
        if not user_id or not group_id:
            return
        meta = MessageReceive(
            bot_id=msg.bot_id,
            bot_self_id=str(bot.self_id),
            user_type="group",
            group_id=group_id,
            user_id=user_id,
            sender={},
            msg_id="",
            user_pm=6,
            content=[
                GsMessage(
                    type="meta-group_ban",
                    data={
                        "user_id": user_id,
                        "group_id": group_id,
                        "duration": dur,
                        "operator_id": str(bot.self_id),
                    },
                )
            ],
        )
        await self._input(meta)

    async def _send_recall_receipt(
        self,
        msg: MessageSend,
        recall_id: str | list[str] | None,
    ) -> None:
        is_direct = msg.target_type == "direct"
        receipt = MessageReceive(
            bot_id=msg.bot_id,
            bot_self_id=msg.bot_self_id,
            user_type="direct" if is_direct else "group",
            group_id=None if is_direct else (msg.target_id or None),
            user_id=(msg.target_id or "") if is_direct else "",
            sender={},
            msg_id="",
            user_pm=6,
            content=[
                GsMessage(
                    type="recall_message_id",
                    data={"echo": msg.echo, "id": recall_id},
                )
            ],
        )
        await self._input(receipt)

    async def send_msg(self) -> None:
        try:
            while True:
                msg = await self.msg_list.get()
                await self.ws.send(msgjson.encode(msg))
        except CancelledError:
            logger.warning(f"与[gsuid-core]断开连接! Bot_ID: {gs_config().gsuid_core_botid}")

    async def start(self) -> None:
        recv_task = asyncio.create_task(self.recv_msg())
        send_task = asyncio.create_task(self.send_msg())
        _, self.pending = await asyncio.wait(
            [recv_task, send_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
