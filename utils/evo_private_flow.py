import asyncio
import logging

from utils.evo_config import EvoError


log = logging.getLogger(__name__)
PRIVATE_FORMS = {"ticket", "avis", "profil set", "profil import"}


async def run_private_workflow(ctx, target, values, invoke):
    tasks = getattr(ctx.bot, "_evo_private_flows", None)
    if tasks is None:
        tasks = ctx.bot._evo_private_flows = {}
    key = (ctx.guild.id, ctx.member.id, target)
    if key in tasks:
        raise EvoError("Ce parcours est déjà en cours. Consulte les messages privés du bot.")
    if len(tasks) >= ctx.config.max_sessions:
        raise EvoError("Trop de parcours sont en cours. Réessaie après la fin d'un parcours.")
    opened = asyncio.Event()
    values["_evo_private_opened"] = opened

    async def workflow():
        try:
            async with asyncio.timeout(1800):
                return await invoke()
        finally:
            tasks.pop(key, None)

    def completed(task):
        if not task.cancelled() and task.exception() is not None:
            log.debug("evo private workflow stopped command=%s error=%s", target, type(task.exception()).__name__)

    task = tasks[key] = asyncio.create_task(workflow())
    task.add_done_callback(completed)
    signal = asyncio.create_task(opened.wait())
    try:
        await asyncio.wait((task, signal), return_when=asyncio.FIRST_COMPLETED)
        if opened.is_set():
            return {"statut": "en attente", "message": "Parcours privé ouvert. Continue dans les messages privés du bot."}
        return await task
    finally:
        signal.cancel()
        if not opened.is_set() and not task.done():
            task.cancel()
        await asyncio.gather(signal, return_exceptions=True)


async def cancel_workflows(bot):
    tasks = list(getattr(bot, "_evo_private_flows", {}).values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
