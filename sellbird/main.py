"""Sellbird's main heartbeat loop."""

import asyncio
import logging
import signal
import sys
from datetime import datetime, time, timedelta

import pytz

from sellbird.brain import Brain
from sellbird.extensions import run_tick_steps
from sellbird.sending_mode import sync_sending_mode
from sellbird.config import (
    ConfigError, load_config, load_env, SellbirdConfig, legacy_sending_held, sending_notice,
    compliance_notice, send_window_of,
)
from sellbird.integrations.mail_provider import NATIVE_PROVIDERS
from sellbird.pidfile import (
    LOCK_FILE, hold_loop_lock, read_pid, release_loop_lock, remove_pid_file, write_pid_file,
)
from sellbird.pipeline import run_profile_stage
from sellbird.state import StateManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("sellbird")


def quiet_http_client_logs():
    """Keep request URLs out of the terminal.

    httpx logs every request at INFO ("HTTP Request: GET https://...") with
    the full query string. Reoon and ZeroBounce only accept their API key as
    a query parameter, so at INFO `sellbird run` would print those keys in
    clear text on every verification. Nothing in those lines is useful to a
    user, so both client loggers sit at WARNING.
    """
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


quiet_http_client_logs()

# Backoff for consecutive failed cycles: 60s, 120s, 240s, ... capped at 15 min
ERROR_BACKOFF_BASE = 60
ERROR_BACKOFF_CAP = 900

# Hard ceiling on one cycle's parallel agents. return_exceptions=True on
# gather() only isolates a task that raises — a task that hangs (a socket or
# lock that never resolves) blocks gather() forever, taking the whole
# heartbeat loop down silently with it. This is the only thing standing
# between one stuck agent and Sellbird freezing for hours with no agent
# knowing it's dead — found in production after exactly that happened.
CYCLE_TIMEOUT_SECONDS = 600          # default; usage.cycle_timeout_minutes replaces it
DEFAULT_CYCLE_TIMEOUT_SECONDS = CYCLE_TIMEOUT_SECONDS
CONFIGURED_CYCLE_TIMEOUT_SECONDS: float | None = None

# Cap on a single quiet-hours sleep chunk. See the quiet-hours block in
# heartbeat() for why this exists — a system sleep/wake cycle during one
# multi-hour asyncio.wait_for left Sellbird silently stalled well past when
# quiet hours actually ended.
QUIET_HOURS_POLL_SECONDS = 300

# Phase-1 tasks that read replies; sending waits for all of them to succeed.
REPLY_READERS = ("handle_replies", "read_replies")


def in_quiet_hours(config: SellbirdConfig) -> bool:
    """Check if we're currently in quiet hours."""
    qh = config.usage.quiet_hours
    tz = pytz.timezone(qh.timezone)
    now = datetime.now(tz).time()
    start = time.fromisoformat(qh.start)
    end = time.fromisoformat(qh.end)

    if start <= end:
        return start <= now <= end
    else:
        # Quiet hours cross midnight (e.g., 22:00 - 07:00)
        return now >= start or now <= end


def sends_through_quiet_hours(config: SellbirdConfig) -> bool:
    """True when quiet hours pause Sellbird's own work but not cold email
    that is due in its recipient's window.

    With a send window in each recipient's time zone, the operator's night
    can be a recipient's morning. Prospecting and writing still sleep, and
    replies wait for the operator's hours as before. A heartbeat wakes only
    when a cold email can go now (Sender.cold_due_in_window): it reads and
    handles replies first (so stop-on-reply has run; reading a reply is what
    consumes it, so it can't be left for the morning), then runs the sender,
    which stages any draft campaign into the outbox (no model call, nothing
    sent) and sends only cold email. Otherwise it does nothing. Native mail
    providers only.
    """
    email = config.channels.email
    window = send_window_of(config)
    return bool(window is not None and window.recipient_timezone
                and email.enabled and email.provider in NATIVE_PROVIDERS)


def seconds_until_quiet_hours_end(config: SellbirdConfig) -> int:
    """Calculate seconds until quiet hours end."""
    qh = config.usage.quiet_hours
    tz = pytz.timezone(qh.timezone)
    now = datetime.now(tz)
    end = time.fromisoformat(qh.end)
    end_today = now.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)

    if end_today <= now:
        # End time is tomorrow
        end_today = end_today + timedelta(days=1)

    delta = end_today - now
    return max(int(delta.total_seconds()), 60)


# When nothing is writable, prospecting pauses for the rest of the day once
# this many unusable prospects (a guessed, invalid or missing email) were
# found in the last 24 hours. Without a working verifier every address is a
# guess, and prospecting every cycle would spend search and verifier credits
# on people Sellbird can never email. Nothing re-checks a guess, so the window
# is a day, never all time: an all-time count would stop Scout for good.
PROSPECT_BACKLOG = 20


def _research_gate(config) -> bool:
    """Whether the Writer holds back prospects whose company has no usable research."""
    return bool(getattr(getattr(config, "writer", None), "research", False))


def _new_counts(summary: dict) -> tuple[int, int]:
    """(all 'new' prospects, the ones the Writer can draft for)."""
    prospects = summary.get("prospects") or {}
    new = (prospects.get("new", 0) if isinstance(prospects, dict) else 0) or 0
    # A summary built without the writable count keeps the old rule.
    writable = summary.get("writable_prospects", new) or 0
    return new, writable


def unusable_backlog_notice(summary: dict) -> str:
    """Why Sellbird paused prospecting for the day, or ""."""
    _, writable = _new_counts(summary)
    recent = summary.get("recent_unusable_prospects", 0) or 0
    if writable or recent < PROSPECT_BACKLOG:
        return ""
    return (
        f"Sellbird found {recent} prospects in the last day, but none has a verified "
        "or catch-all email, so it paused prospecting for about a day to save search "
        "and verifier credits. Add an email verifier key (REOON_API_KEY, "
        "ZEROBOUNCE_API_KEY or HUNTER_API_KEY in .env) or check it still has credits. "
        "`sellbird export --all` exports the list as it is."
    )


async def decide_next_action(
    brain: Brain,
    state: StateManager,
    config: SellbirdConfig,
    summary: dict | None = None,
    sending_blocked: bool = False,
) -> str:
    """Decide what Sellbird should do next based on current state.

    Uses deterministic priority rules (send_campaign > write_campaign >
    prospect > idle) instead of burning a Claude call on a decision that is
    fully derivable from pipeline counts. This saves budget every cycle and
    removes a fragile LLM string-parsing step.

    ``sending_blocked`` is set once a cycle has found that sending can't run
    now (replies couldn't be read, or the brain is paused): drafts waiting to
    deploy then don't count, so the cycle does the next job instead of
    choosing a send that can't happen.

    Replies are not an action here: the handler rides along every cycle
    there is a mailbox or an open conversation to read. Making an open
    conversation the top priority starved everything else for as long as it
    stayed open, and one waiting on the prospect can stay open for weeks.
    """
    if summary is None:
        summary = await state.get_state_summary(_research_gate(config))

    # Only prospects the Writer can draft for trigger writing: one with a
    # guessed email stays 'new' for good, and counting it starved Scout.
    new_prospects, writable = _new_counts(summary)
    draft_campaigns = summary.get("draft_campaigns", 0) or 0

    # Drafts that can't deploy must not win the cycle: choosing send_campaign
    # for them every cycle would starve the writer and scout forever. That's
    # held Instantly drafts, any draft with the email channel off (the
    # list-building setup), and native drafts while the kill switch is set
    # (the Sender stages nothing until sending resumes).
    email = getattr(getattr(config, "channels", None), "email", None)
    native_paused = (summary.get("sending_paused")
                     and getattr(email, "provider", "") != "instantly")
    # A native send phase held by unread replies (an inbox Sellbird can't
    # read) deploys nothing either; choosing it every cycle starved the
    # Scout and Writer until the inbox was fixed.
    read_held = summary.get("sends_held") and getattr(email, "provider", "") != "instantly"
    held = (legacy_sending_held(config) or native_paused or read_held or sending_blocked
            or not getattr(email, "enabled", True))
    deployable = 0 if held else draft_campaigns

    if deployable > 0:
        action, reason = "send_campaign", f"{draft_campaigns} draft campaign(s) ready to deploy"
    elif writable > 0:
        action, reason = "write_campaign", f"{writable} new prospect(s) with no drafts ready"
    elif unusable_backlog_notice(summary):
        action, reason = "idle", "a day's worth of prospects with no usable email"
        logger.warning(unusable_backlog_notice(summary))
    else:
        action, reason = "prospect", f"{new_prospects} new prospect(s), none ready to write for"

    logger.info(f"Decision: {action} ({reason})")
    return action


def _agent_tasks(action: str, scout, writer, analyst) -> list:
    """The (name, coroutine) pairs an action runs, besides sending and replies."""
    if action == "prospect":
        # Analyst is cheap (no Claude calls): keep analytics fresh.
        return [("prospect", scout.run()), ("analyze", analyst.run())]
    if action == "write_campaign":
        return [("write_campaign", writer.run())]
    if action == "idle":
        return [("analyze", analyst.run())]
    return []


def _cycle_limit() -> float:
    """The configured cycle limit, unless CYCLE_TIMEOUT_SECONDS was set to something else
    (a test or a caller overriding it), which wins."""
    if CYCLE_TIMEOUT_SECONDS != DEFAULT_CYCLE_TIMEOUT_SECONDS:
        return CYCLE_TIMEOUT_SECONDS
    return CONFIGURED_CYCLE_TIMEOUT_SECONDS or CYCLE_TIMEOUT_SECONDS


async def _run_agents(tasks: list) -> dict:
    """Run (name, coroutine) pairs in parallel; return {name: outcome}.

    Errors are caught per task so one bad agent never takes down the cycle,
    and the whole batch is bounded so one HUNG agent (no exception, just
    never returns) can't either. A task's outcome is what it returned, or
    the exception it raised; a task cut off by the bound has no outcome.
    """
    if not tasks:
        return {}
    if len(tasks) > 1:
        logger.info(f"Running {len(tasks)} agents in parallel: {[t[0] for t in tasks]}")
    limit = _cycle_limit()
    futures = [asyncio.ensure_future(t[1]) for t in tasks]
    try:
        done, pending = await asyncio.wait(futures, timeout=limit)
    except asyncio.CancelledError:          # shutting down: leave nothing running behind us
        for f in futures:
            f.cancel()
        await asyncio.gather(*futures, return_exceptions=True)
        raise
    if pending:
        # Only the agents still running are cut off. One that already finished (the reply
        # check takes seconds) keeps its outcome, so a slow Writer can't make Sellbird
        # think replies were never read and hold every send.
        logger.error(
            f"Cycle timed out after {limit}s with "
            f"{[t[0] for t, f in zip(tasks, futures) if f in pending]} still running — "
            "cancelled, moving on to the next heartbeat instead of hanging forever."
        )
        for f in pending:
            f.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    outcomes = {}
    for (name, _), future in zip(tasks, futures):
        if future in pending:
            continue                        # cut off: it has no outcome
        if future.cancelled():
            raise asyncio.CancelledError()
        error = future.exception()
        if error is not None:
            logger.error(f"Agent {name} failed: {error}", exc_info=error)
            outcomes[name] = error
        else:
            outcomes[name] = future.result()
    return outcomes


async def _interruptible_sleep(seconds: float, stop_event: asyncio.Event) -> bool:
    """Sleep up to `seconds`, waking immediately on shutdown.

    Returns True if a shutdown was requested during the sleep.
    """
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


def send_hold_reason(unread: list, paused: str, read_problem: str) -> str | None:
    """What to record about this cycle's send phase: why sending is held by
    unread replies, "" when it ran (clear the note), or None to leave the
    note alone (a paused brain has its own Today card)."""
    if paused:
        return None
    if unread:
        return read_problem or "replies couldn't all be read and handled."
    return ""


async def record_send_phase(state, held_reason: str):
    """Note why sending was held this cycle (Today and `sellbird status` show
    it), or clear the note when sending ran. Never stops the loop."""
    try:
        if held_reason:
            await state.note_sends_held(held_reason)
        else:
            await state.clear_sends_held()
    except Exception as e:
        logger.warning(f"Couldn't record the send hold: {e}")


async def heartbeat(stop_event: asyncio.Event | None = None):
    """Sellbird's main loop. Wakes up, decides, acts, sleeps. Repeat."""
    if stop_event is None:
        stop_event = asyncio.Event()

    logger.info("=" * 60)
    logger.info("Sellbird is online.")
    logger.info("=" * 60)

    try:
        config = load_config()
    except (ConfigError, Exception) as e:
        if isinstance(e, (KeyboardInterrupt, asyncio.CancelledError)):
            raise
        logger.error(f"Cannot start — configuration error:\n{e}")
        return
    env = load_env()
    state = StateManager()
    brain = Brain(state, config.brain)
    logger.info(
        f"Thinking with {brain.provider_label}"
        + (f" ({brain.model})" if brain.model else "")
        + ". Change brain.provider in sellbird.yaml to switch."
    )
    for line in getattr(brain, "routes_summary", list)():
        logger.info(f"Brain route: {line}")
    for notice in (sending_notice(config), compliance_notice(config)):
        if notice:
            logger.warning("=" * 60)
            logger.warning(notice)
            logger.warning("=" * 60)

    await state.init_db()
    logger.info("Database initialized.")

    # Import agents here to avoid circular imports
    from sellbird.agents.scout import Scout
    from sellbird.agents.writer import Writer
    from sellbird.agents.sender import Sender
    from sellbird.agents.handler import Handler
    from sellbird.agents.analyst import Analyst

    scout = Scout(brain, state, config, env)
    writer = Writer(brain, state, config, env)
    sender = Sender(brain, state, config, env)
    handler = Handler(brain, state, config, env)
    analyst = Analyst(state)

    global CONFIGURED_CYCLE_TIMEOUT_SECONDS
    CONFIGURED_CYCLE_TIMEOUT_SECONDS = config.usage.cycle_timeout_minutes * 60
    interval = config.usage.heartbeat_interval_minutes * 60
    max_calls = max(int(200 * (config.usage.max_daily_claude_percent / 100)), 1)
    consecutive_errors = 0

    while not stop_event.is_set():
        try:
            # 0. Approval or autopilot, as the config file says now: the
            # dashboard can switch it while Sellbird runs.
            await sync_sending_mode(config, state)

            # 1. Check quiet hours. With send windows in recipients' own time
            # zones, quiet hours only stop prospecting and writing: a cycle
            # still reads replies and sends what's due (sends_through_quiet_hours).
            quiet = in_quiet_hours(config)
            send_only = quiet and sender.is_native and sends_through_quiet_hours(config)
            if quiet and not send_only:
                sleep_for = seconds_until_quiet_hours_end(config)
                logger.info(f"Quiet hours. Sleeping for {sleep_for // 60} minutes.")
                # Sleep in short polled chunks rather than one multi-hour
                # wait: found in production that a system sleep/wake cycle
                # during a long asyncio.wait_for left the process silently
                # stalled for the rest of the quiet-hours window (11+ hours
                # in one case) instead of resuming once the Mac woke up.
                # Re-checking wall-clock quiet hours every few minutes
                # bounds the worst case to QUIET_HOURS_POLL_SECONDS instead
                # of however long the missed timer would have run.
                shutting_down = False
                while in_quiet_hours(config):
                    if await _interruptible_sleep(QUIET_HOURS_POLL_SECONDS, stop_event):
                        shutting_down = True
                        break
                if shutting_down:
                    break
                continue
            # Quiet hours wake only for cold email that can go now: due,
            # inside its recipient's window, not held by a cap or a pause.
            # Replies wait for the operator's hours, as they always have.
            sender.cold_only = send_only
            if send_only and not await sender.cold_due_in_window():
                logger.info(
                    f"Quiet hours. No cold email can go now; checking again in "
                    f"{config.usage.heartbeat_interval_minutes} minutes."
                )
                if await _interruptible_sleep(interval, stop_event):
                    break
                continue

            # 2. Is the brain usable at all? (Codex: CLI version, isolation,
            # login, account and model checked without a prompt.) If not, do nothing
            # this cycle — no replies consumed, nothing written or sent —
            # and say why, rather than running agents that would each fail.
            problem = await brain.preflight()
            if problem:
                logger.error(
                    f"Sellbird is paused: {problem} Nothing was sent or changed. "
                    f"Re-checking in {config.usage.heartbeat_interval_minutes} minutes."
                )
                if await _interruptible_sleep(interval, stop_event):
                    break
                continue

            # 3. Check usage budget (real subscription quota when readable,
            # else Sellbird's own call counter)
            if not await brain.is_within_budget(
                max_calls, max_percent=config.usage.max_daily_claude_percent
            ):
                if sender.is_native:   # the sender itself honours the kill switch
                    # Sending an approved first email needs no model call, so the
                    # budget doesn't hold it. Replies aren't read (that takes the
                    # model), so follow-ups and replies wait for the budget.
                    logger.info(
                        f"{brain.provider_label} usage limit reached "
                        f"({config.usage.max_daily_claude_percent}% of quota or "
                        f"{max_calls} calls): sending approved first emails only. "
                        "Replies, follow-ups, writing and research wait for the budget."
                    )
                    sender.first_only = True
                    try:
                        await asyncio.wait_for(sender.run(), timeout=CONFIGURED_CYCLE_TIMEOUT_SECONDS)
                    except Exception as e:
                        logger.error(f"Sending while the budget is spent failed: {e}")
                    finally:
                        sender.first_only = False
                    if await _interruptible_sleep(interval, stop_event):
                        break
                    continue
                logger.info(
                    f"{brain.provider_label} usage limit reached "
                    f"({config.usage.max_daily_claude_percent}% of quota or "
                    f"{max_calls} calls). Sleeping 1h, then re-checking."
                )
                if await _interruptible_sleep(3600, stop_event):
                    break
                continue

            # 4. Decide what to do (in quiet hours: only read replies and send)
            if send_only:
                logger.info("Quiet hours: reading replies, then sending what's due "
                            "in recipients' own time zones.")
                summary = {}
                action = "quiet_hours_send"
            else:
                logger.info("Checking pipeline state...")
                summary = await state.get_state_summary(_research_gate(config))
                action = await decide_next_action(brain, state, config, summary=summary)

            # 5. Execute — run independent agents in parallel where possible
            # Handler is always safe to run alongside other agents
            tasks = []
            # An auto-reply handed to you was open until now: keep reading for it.
            has_open_convos = (summary.get("open_conversations", 0)
                               + summary.get("auto_reply_handoffs", 0)) > 0

            tasks.extend(_agent_tasks(action, scout, writer, analyst))

            # Sending happens after the reply readers have finished (see the
            # phases below): the handler's stop-on-reply must cancel follow-ups
            # to people who just replied before anything is sent. Native mail
            # providers drain the outbox every cycle, so their mailbox is
            # read every cycle too; any provider is read while a conversation
            # is open.
            send_tasks = []
            if action == "send_campaign":
                send_tasks.append(("send_campaign", sender.run))
            elif sender.is_native:
                send_tasks.append(("send_outbox", sender.run))
            if sender.is_native or has_open_convos:
                tasks.append(("handle_replies", handler.run()))

            # Profiling rides along every cycle. It is three HTTP requests per
            # business with no model call, so it costs nothing against the
            # Claude budget the rest of this loop is rationing — and it is what
            # turns a name and a domain into something worth writing about.
            if summary.get("unprofiled", 0):
                tasks.append(("profile", run_profile_stage(state, limit=25, config=config)))

            # Phase 1: read replies. Phase 2: send. Phase 3: everything else.
            # Stop-on-reply must cancel follow-ups to people who just replied
            # before anything is sent, so the readers still go first. The slow
            # work (the Writer, the Scout: model calls that can take minutes
            # each) runs after sending, so emails you approved go out on time
            # instead of waiting for a draft that's still being written.
            readers = [t for t in tasks if t[0] in REPLY_READERS]
            others = [t for t in tasks if t[0] not in REPLY_READERS]
            outcomes = await _run_agents(readers)

            if send_tasks:
                unread = [n for n, _ in readers
                          if n in REPLY_READERS and outcomes.get(n) is not True]
                paused = brain.paused_reason
                if paused or unread:
                    reason = paused or "replies couldn't all be read and handled."
                    logger.error(
                        f"Not sending this cycle: {reason} Queued emails wait "
                        "until replies can be read again."
                    )
                    held = send_hold_reason(unread, paused, getattr(handler, "last_read_problem", ""))
                    if held is not None:
                        await record_send_phase(state, held)
                    if action == "send_campaign":
                        # Choosing the send again every cycle would starve the
                        # writer and the scout for as long as sending is blocked
                        # (a Gmail sign-in that expired, say): do the next job.
                        action = await decide_next_action(
                            brain, state, config, summary=summary, sending_blocked=True)
                        others = others + _agent_tasks(action, scout, writer, analyst)
                else:
                    await record_send_phase(state, send_hold_reason([], "", ""))
                    await _run_agents([(name, run()) for name, run in send_tasks])

            outcomes.update(await _run_agents(others))

            # 6. Log the action (best-effort; never kills the loop)
            try:
                await state.log_action(action_type=action, agent="main")
            except Exception as e:
                logger.warning(f"Failed to log action '{action}': {e}")

            # 6a. Texts (sellbird.texting): read what arrived, then send what a
            # person approved and the consent check allows. Off unless turned on.
            try:
                from sellbird import texting
                texts = await asyncio.wait_for(texting.tick(state, config), timeout=120)
                if any(texts.values()):
                    logger.info(f"Texts: {texts}")
            except Exception as e:
                logger.warning(f"Texts: this cycle's pass failed: {type(e).__name__}")

            # 6a2. Brand mentions (sellbird.mentions): search for the watched
            # terms when a check is due. Nothing runs until a term is watched.
            try:
                from sellbird import mentions
                seen = await asyncio.wait_for(mentions.tick(state, config), timeout=300)
                if seen:
                    logger.info(f"Mentions: {seen.get('found', 0)} new from {seen.get('searches', 0)} searches."
                                + (f" Problems: {'; '.join(seen['problems'])}" if seen.get("problems") else ""))
            except Exception as e:
                logger.warning(f"Mentions: this cycle's check failed: {type(e).__name__}")

            # 6b. Events for other tools (sellbird.events): send whatever this
            # cycle, or the dashboard since the last one, has queued.
            try:
                from sellbird.events import deliver_pending
                sent = await asyncio.wait_for(deliver_pending(config, state), timeout=120)
                if sent["delivered"] or sent["failed"]:
                    logger.info(f"Events: {sent['delivered']} delivered, {sent['failed']} to retry.")
            except Exception as e:
                logger.warning(f"Events: delivery pass failed: {type(e).__name__}")

            # 7. Extensions' tick steps (sellbird.extensions). Each is
            # isolated: a failing step is logged and never stops the loop.
            await run_tick_steps(config, state)

            consecutive_errors = 0

            # 8. Sleep until next heartbeat
            logger.info(
                f"Cycle complete. Sleeping for {config.usage.heartbeat_interval_minutes} minutes."
            )
            if await _interruptible_sleep(interval, stop_event):
                break

        except (KeyboardInterrupt, asyncio.CancelledError):
            break
        except Exception as e:
            consecutive_errors += 1
            backoff = min(
                ERROR_BACKOFF_BASE * (2 ** (consecutive_errors - 1)),
                ERROR_BACKOFF_CAP,
            )
            logger.error(
                f"Error in heartbeat (failure #{consecutive_errors}): {e}",
                exc_info=True,
            )
            logger.info(f"Recovering... sleeping {backoff}s before retry.")
            if await _interruptible_sleep(backoff, stop_event):
                break

    logger.info("Sellbird shutting down. Deals don't close themselves, but I need a break.")


def _needs_setup() -> bool:
    """Check if Sellbird needs first-time setup."""
    from sellbird.paths import PROJECT_ROOT
    from sellbird.config import _find_config_file, ConfigFileNotFoundError

    env_file = PROJECT_ROOT / ".env"

    # If .env doesn't exist, definitely needs setup
    if not env_file.exists():
        return True

    # sellbird.local.yaml wins over the tracked sellbird.yaml template, same
    # resolution order the real config loader uses (see config.py).
    try:
        config_file = _find_config_file()
    except ConfigFileNotFoundError:
        return True

    try:
        import yaml
        from sellbird.textio import read_user_text
        config = yaml.safe_load(read_user_text(config_file))
        if not isinstance(config, dict):
            return True
        company = (config.get("persona") or {}).get("company", "")
        if company in ("Your Company", ""):
            return True
    except Exception:
        return True

    return False


async def _run_with_signals():
    """Run the heartbeat with SIGINT/SIGTERM wired to a graceful shutdown."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str):
        if stop_event.is_set():
            logger.info("Second shutdown signal — exiting immediately.")
            sys.exit(1)
        logger.info(f"Received {sig_name}. Finishing current work, then shutting down...")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except (NotImplementedError, RuntimeError):
            # Windows / non-main-thread fallback
            signal.signal(sig, lambda s, f: _request_shutdown(signal.Signals(s).name))

    await heartbeat(stop_event)


def main():
    """Entry point."""
    # Check for first-time setup
    if _needs_setup():
        if not sys.stdin.isatty():
            # Started by the dashboard or a service: nobody can answer the wizard.
            print("Sellbird isn't set up yet. Run `sellbird setup` in a terminal first.")
            sys.exit(1)
        print("\n  First time running Sellbird? Let's get you set up.\n")
        from sellbird.setup import run_setup
        asyncio.run(run_setup())
        return

    # One loop at a time: two would both drain the same Outbox. The lock
    # also tells the dashboard the PID file names a live loop.
    lock = hold_loop_lock(LOCK_FILE)
    if lock is None:
        running = read_pid()
        print(f"Sellbird is already running{f' (pid {running})' if running else ''}. "
              "Stop it first, from the dashboard or with Ctrl+C in its terminal.")
        sys.exit(1)
    write_pid_file()
    try:
        asyncio.run(_run_with_signals())
    except KeyboardInterrupt:
        logger.info("Goodbye.")
    finally:
        remove_pid_file()
        release_loop_lock(lock)


if __name__ == "__main__":
    from sellbird.textio import utf8_stdio
    utf8_stdio()
    main()
