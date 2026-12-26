"""Single-process, read-only archive intake. Public diagnostics are fixed labels only."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import get_args

from audit.clients.karakutu import ArchiveState, own_read_outcome
from audit.db import ArticleStoreError
from audit.poll_controls import PollControls


logger = logging.getLogger(__name__)


def enable_cycle_log():
    """Uvicorn configures only its own loggers; give the one-line cycle log a stderr handler."""
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)

# Distinct articles in a terminal automatic failure streak before persisting a pause.
POLL_FAILURE_PAUSE = 3
# Initial retry delay for failed text reads or articles that cannot be submitted.
ARCHIVE_TEXT_RETRY_SECONDS = 10 * 60
DECISION_REFRESH_MAX_READS = 10
DECISION_REFRESH_MIN_AGE = timedelta(hours=24)
DECISION_REFRESH_DECIDED_MIN_AGE = timedelta(days=7)
DECISION_REFRESH_PAUSE_SECONDS = 1.0
ARCHIVE_FAILURES = frozenset(get_args(ArchiveState)) - {"ok", "unchecked", "disabled"}


def utc_now():
    return datetime.now(timezone.utc)


def archive_text_failed(state, identity, *, previous_failures=0):
    """Share an in-memory exponential cooldown between reads and submissions."""
    failures = max(state.article_fill_failures.get(identity, 0), previous_failures) + 1
    state.article_fill_failures[identity] = failures
    # Eight doublings already exceed the cap; bound the exponent for long outages.
    delay = min(ARCHIVE_TEXT_RETRY_SECONDS * 2 ** min(failures - 1, 8), 24 * 3600)
    state.article_fill_attempts[identity] = state.article_fill_clock() + delay


async def store_in_thread(function, *args, **kwargs):
    """Finish persistence before cancellation releases its lock or closes the store."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        # A worker failure must never replace shutdown cancellation. Keep the
        # connection/lock alive even if cancellation is requested again while draining.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()  # Retrieve a failed worker's exception without exposing it.
        raise cancelled


def sweep_key(ref):
    archive_id = ref[3:]
    return (len(archive_id), archive_id, ref)


class ArchivePoller:
    def __init__(self, settings, state, client, fill_archive_text, submit, *,
                 archive_bound, model_ready=None, model_signature=None, clock=utc_now,
                 sleep=asyncio.sleep, startup_delay=1):
        self.settings, self.state, self.client = settings, state, client
        self.fill_archive_text, self.submit = fill_archive_text, submit
        self.archive_bound = archive_bound
        self.model_ready = model_ready
        # The current workflow's model assignments; readiness holds only for those.
        self.model_signature = model_signature
        self.checked_models = None
        self.clock, self.sleep, self.startup_delay = clock, sleep, startup_delay
        self.controls = PollControls(settings, state.store)
        self.controls_lock = asyncio.Lock()
        self.run_outcome_lock = asyncio.Lock()
        self.consecutive_run_failures = 0
        self.failure_article_refs: set[str] = set()
        self.auto_audit_pause_reason = None
        self.wake = asyncio.Event()
        self.next_poll_at = None
        self.schedule_revision = 0
        self.last = None
        self.last_success = None
        self.history = []
        self.gaps = []
        # A failed reload after a saved gap or an Import retries on later cycles.
        self.gaps_stale = False
        self.loaded = False
        self.next_wait = self.controls.effective.interval_minutes * 60
        self.archive_skips = 0
        self.window_days = 0
        self.decisions_checked = self.decisions_changed = 0
        self.queue_stop = None
        # Fresh intake resumes after its last bounded sweep position.
        # Deferred retries alternate a separate FIFO with that fresh sweep.
        # This position lives in memory and resets on restart.
        self.sweep_after = None
        self.deferred_retries: dict[str, None] = {}
        self.deferred_first = True
        self.cycle_lock = asyncio.Lock()

    @property
    def unavailable_reason(self):
        if self.settings.mode == "test":
            return "test_mode"
        if self.client is None or not self.client.enabled:
            return "archive_disabled"
        return None

    @property
    def can_run(self):
        return self.unavailable_reason is None

    @property
    def enabled(self):
        return self.can_run and self.controls.effective.polling_enabled

    async def update_controls(self, values, reset=None):
        async with self.controls_lock:
            return await self._write_controls(values, reset)

    async def _write_controls(self, values, reset=None):
        """Persist and apply controls while the caller holds controls_lock."""
        previous = self.controls.effective
        await store_in_thread(self.state.store.update_poll_overrides, values, reset)
        self.controls.apply(values, reset)
        current = self.controls.effective
        if current.auto_audit_enabled and (
                values.get("auto_audit_enabled") is True
                or not previous.auto_audit_enabled
                or (reset is not None
                    and (not reset or "auto_audit_enabled" in reset))):
            self.auto_audit_pause_reason = None
            self.consecutive_run_failures = 0
            self.failure_article_refs.clear()
        if (previous.polling_enabled != current.polling_enabled
                or previous.interval_minutes != current.interval_minutes):
            self.schedule_revision += 1
            self.next_wait = current.interval_minutes * 60
            self.schedule(self.next_wait)
            self.wake.set()
        return self.controls.describe()

    async def record_run_outcome(self, *, failed: bool, article_ref: str | None = None):
        """Count each failed article once per streak, in this process."""
        try:
            async with self.run_outcome_lock:
                if not failed:
                    self.consecutive_run_failures = 0
                    self.failure_article_refs.clear()
                    return
                if article_ref is None or article_ref not in self.failure_article_refs:
                    if article_ref is not None:
                        self.failure_article_refs.add(article_ref)
                    self.consecutive_run_failures += 1
                async with self.controls_lock:
                    # Enabling may have reset the count while this task waited.
                    if (self.consecutive_run_failures >= POLL_FAILURE_PAUSE
                            and self.controls.effective.auto_audit_enabled):
                        await self._write_controls({"auto_audit_enabled": False})
                        self.auto_audit_pause_reason = "repeated_run_failures"
                        logger.info("auto-audit paused: repeated_run_failures")
        except Exception:
            # A failed pause write is retried on the next failed run. Never let
            # persistence errors escape into execution or expose their contents.
            pass

    def schedule(self, seconds):
        self.next_poll_at = (self.clock() + timedelta(seconds=seconds)
                             if self.enabled else None)

    def status(self):
        values = self.controls.effective
        return {
            "enabled": self.enabled,
            "polling_enabled": values.polling_enabled,
            "paused": not values.polling_enabled,
            "running": self.cycle_lock.locked(),
            "reason": self.unavailable_reason,
            "next_poll_at": self.next_poll_at.isoformat() if self.next_poll_at else None,
            "source": {name: field["source"] for name, field in self.controls.describe().items()},
            "interval_minutes": values.interval_minutes if self.enabled else 0,
            "auto_audit_enabled": self.enabled and values.auto_audit_enabled,
            "auto_audit_pause_reason": self.auto_audit_pause_reason,
            "auto_audit_max_per_poll": values.auto_audit_max_per_poll,
            "last": self.last,
            "lookback_days": values.lookback_days,
            "history": self.history,
            "gaps": self.gaps,
            "last_success_at": self.last_success.isoformat() if self.last_success else None,
        }

    async def load_state(self):
        try:
            saved = await store_in_thread(self.state.store.poll_status)
            # Cycles whose history write failed exist only in memory; keep them visible.
            unsaved = [cycle for cycle in self.history if cycle.get("history_error")]
            self.history = sorted([*unsaved, *saved["history"]],
                                  key=lambda cycle: cycle["started_at"], reverse=True)[:20]
            self.last_success = (datetime.fromisoformat(saved["last_success_at"])
                                 if saved["last_success_at"] else None)
            self.gaps = saved["gaps"]
            self.loaded = True
        except Exception:
            # The cycle will retry and report poll_error, never persistence text.
            return False
        return True

    async def refresh_gaps(self):
        try:
            saved = await store_in_thread(self.state.store.poll_status)
            self.gaps = saved["gaps"]
            self.gaps_stale = False
        except Exception:
            # Keep the last known list if storage is temporarily unavailable.
            self.gaps_stale = True

    async def model_reason(self):
        """None when the current workflow's models can run audits, else a fixed label."""
        if self.model_ready is None:
            return None
        signature = self.model_signature() if self.model_signature else None
        try:
            reason = await self.model_ready()
        except Exception:
            reason = "model_unavailable"
        if (reason is None and self.model_signature is not None
                and self.model_signature() != signature):
            # Assignments changed while probing: the answer was for another workflow.
            reason = "model_unavailable"
        self.checked_models = signature
        return reason

    def archive_failure(self, fallback="archive_error"):
        state = getattr(self.client, "state", None)
        return state if state in ARCHIVE_FAILURES else fallback

    async def own_read(self, function, *args, **kwargs):
        """Keep another caller's last read out of this read's decision."""
        with own_read_outcome() as outcome:
            result = await function(*args, **kwargs)
        state = outcome.get("state")
        if not outcome and not getattr(self.client, "reports_read_state", False):
            state = getattr(self.client, "state", None)
        return result, state

    async def wait(self, seconds):
        """Race the injectable timer against control changes; drain both on shutdown."""
        timer = asyncio.create_task(self.sleep(seconds))
        changed = asyncio.create_task(self.wake.wait())
        try:
            done, _ = await asyncio.wait({timer, changed}, return_when=asyncio.FIRST_COMPLETED)
            if timer in done:
                await timer
            return changed in done
        finally:
            for task in (timer, changed):
                task.cancel()
            await asyncio.gather(timer, changed, return_exceptions=True)

    async def run(self):
        # A dormant task allows an environment-disabled schedule to resume at runtime.
        if not self.can_run:
            return
        self.schedule(self.startup_delay)
        try:
            while True:
                self.wake.clear()
                if not self.enabled:
                    self.next_poll_at = None
                    await self.wake.wait()
                    continue
                if self.next_poll_at is None:
                    self.schedule(self.next_wait)
                seconds = max(0, (self.next_poll_at - self.clock()).total_seconds())
                if await self.wait(seconds) or self.wake.is_set():
                    continue
                if self.cycle_lock.locked():
                    await self.wake.wait()
                    continue
                if self.enabled:
                    await self.run_cycle()
        finally:
            self.next_poll_at = None

    async def run_cycle(self, *, manual=False):
        """Run one cycle; API callers check the lock before requesting a manual cycle."""
        async with self.cycle_lock:
            try:
                revision = self.schedule_revision
                values = self.controls.effective
                self.next_poll_at = None
                cycle = {"started_at": self.clock().isoformat(), "finished_at": None,
                         "outcome": "ok", "reason": None, "found": 0, "new": 0,
                         "updated": 0, "queued": 0, "unreadable": 0,
                         "history_error": False, "gap": None}
                self.window_days = 0
                self.decisions_checked = self.decisions_changed = 0
                # Why the queue step queued what it did (a fixed label for the cycle log).
                self.queue_stop = None
                try:
                    if not self.loaded and not await self.load_state():
                        raise RuntimeError("poll_error")
                    reason = await self._cycle(cycle, values, manual=manual)
                except asyncio.CancelledError:
                    cycle.update(outcome="skipped", reason="shutdown",
                                 finished_at=self.clock().isoformat())
                    try:
                        await store_in_thread(self.state.store.save_poll_cycle, cycle)
                    except Exception:
                        cycle["history_error"] = True
                    finally:
                        self.history = [cycle, *self.history][:20]
                    raise
                except Exception:
                    # Do not retain exceptions or log their text, including persistence errors.
                    reason = "poll_error"
                if reason:
                    cycle.update(outcome="skipped", reason=reason)
                cycle["finished_at"] = self.clock().isoformat()
                try:
                    await store_in_thread(self.state.store.save_poll_cycle, cycle)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    cycle["history_error"] = True
                self.history = [cycle, *self.history][:20]
                reason = cycle["reason"]
                base = self.controls.effective.interval_minutes * 60
                if cycle["outcome"] == "ok":
                    self.archive_skips = 0
                    self.next_wait = base
                elif reason in ARCHIVE_FAILURES or (reason or "").startswith("archive_"):
                    # Double up to an hour, but never shorten the configured interval.
                    self.archive_skips += 1
                    self.next_wait = max(
                        base, min(base * 2 ** min(self.archive_skips, 12), 3600))
                else:
                    self.next_wait = base
                logger.info(
                    "poll outcome=%s reason=%s found=%d new=%d updated=%d queued=%d "
                    "unreadable=%d queue_stop=%s window_days=%.3f "
                    "decisions_checked=%d decisions_changed=%d",
                    cycle["outcome"], cycle["reason"], cycle["found"], cycle["new"],
                    cycle["updated"], cycle["queued"], cycle["unreadable"],
                    # A skip reason wins over a queue label set before the cycle stopped.
                    cycle["reason"] or self.queue_stop, self.window_days,
                    self.decisions_checked, self.decisions_changed)
                # Keep the original last-cycle contract; history adds update counts.
                self.last = {key: value for key, value in cycle.items() if key != "updated"}
                if revision == self.schedule_revision:
                    self.schedule(self.next_wait)
                return cycle if manual else self.last
            finally:
                if manual:
                    self.wake.set()

    @property
    def auto_queue_enabled(self):
        return self.enabled and self.controls.effective.auto_audit_enabled

    async def _refresh_decisions(self):
        try:
            store = self.state.store
            candidates = await store_in_thread(
                store.decision_refresh_candidates,
                older_than=(self.clock() - DECISION_REFRESH_MIN_AGE).isoformat(),
                decided_older_than=(
                    self.clock() - DECISION_REFRESH_DECIDED_MIN_AGE).isoformat(),
                limit=DECISION_REFRESH_MAX_READS)
            for index, candidate in enumerate(candidates[:DECISION_REFRESH_MAX_READS]):
                if index:
                    await self.sleep(DECISION_REFRESH_PAUSE_SECONDS)
                audit, state = await self.own_read(
                    self.client.audit_for_article, candidate["archive_id"])
                self.decisions_checked += 1
                self.decisions_changed += await store_in_thread(
                    store.record_decision, candidate["ref"], audit,
                    checked_at=candidate["checked_at"])
                if audit is None and state in ARCHIVE_FAILURES:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            # Refresh is best effort; listing outcome and backoff remain authoritative.
            pass

    async def _cycle(self, cycle, values, *, manual=False):
        if not self.can_run or (not manual and not self.enabled):
            return "disabled"
        lock = self.state.article_import_lock
        if lock.locked():
            return "import_in_progress"
        async with lock:
            if not await self.archive_bound():
                return "archive_changed"
            end = self.clock()
            oldest = end - timedelta(days=values.lookback_days)
            resume = (min(self.last_success - timedelta(days=1), end - timedelta(days=2))
                      if self.last_success else oldest)
            start = max(oldest, resume)
            # Only time after the saved position counts as skipped; a short lookback
            # merely trims the resume overlap, which never opens a gap.
            gap = ({"from": self.last_success.isoformat(), "to": oldest.isoformat(),
                    "causes": ["lookback"]}
                   if self.last_success and self.last_success < oldest else None)
            self.window_days = (end - start).total_seconds() / 86400
            try:
                items = await self.client.audits_created_between(
                    int(start.timestamp()), int(end.timestamp()),
                    require_complete=True, continue_past_cap=True)
                listing_reason = getattr(self.client, "listing_reason", None)
                covered_from = getattr(self.client, "listing_covered_from", None)
            except Exception:
                if getattr(self.client, "reports_read_state", False):
                    # No outcome of its own: never report another caller's last read.
                    return "archive_error"
                return self.archive_failure()
            if items is None:
                if getattr(self.client, "reports_read_state", False):
                    # The listing's own outcome, never another caller's last read.
                    return listing_reason or "archive_page_failed"
                if listing_reason and listing_reason != "archive_page_failed":
                    return listing_reason
                return self.archive_failure("archive_page_failed")
            if listing_reason == "archive_page_cap" and covered_from is not None:
                covered = datetime.fromtimestamp(covered_from, timezone.utc)
                # The resume overlap before the saved position was read already.
                unread = max(start, self.last_success) if self.last_success else start
                if covered > unread:
                    if gap:
                        gap["to"] = covered.isoformat()
                        gap["causes"].append("page_cap")
                    else:
                        gap = {"from": unread.isoformat(), "to": covered.isoformat(),
                               "causes": ["page_cap"]}
            self.archive_skips = 0
            cycle["found"] = len(items)
            counts = await store_in_thread(self.state.store.import_articles, items)
            cycle["new"] = counts["imported"]
            cycle["updated"] = counts["updated"]
            self.decisions_changed += counts.get("decisions_changed", 0)
            await store_in_thread(self.state.store.save_poll_position, end.isoformat(), gap)
            self.last_success = end
            cycle["gap"] = gap
            if gap or self.gaps_stale:
                await self.refresh_gaps()
        await self._refresh_decisions()
        if not self.auto_queue_enabled:
            self.queue_stop = "auto_audit_off"
            return None
        if self.state.queue_paused:
            return "queue_paused"
        reason = await self.model_reason()
        if reason is not None:
            self.queue_stop = reason
            return reason
        store = self.state.store
        budget = values.auto_audit_max_per_poll - store.active_poll_runs()
        if budget <= 0:
            # Only queued or running poll runs count; finished runs free the budget.
            self.queue_stop = "batch_running"
            return None
        attempts, reads = 0, 0
        read_limit = values.auto_audit_max_per_poll
        due_retries, fresh = await store_in_thread(store.automatic_candidates)
        due_refs = set(due_retries)
        self.deferred_retries = {ref: None for ref in self.deferred_retries
                                 if ref in due_refs}
        priority = [ref for ref in due_retries if ref not in self.deferred_retries]
        rotating = fresh
        if self.sweep_after is not None:
            # Same order as the store query: archive id in numeric order, then ref.
            after = sweep_key(self.sweep_after)
            rotating = ([ref for ref in rotating if sweep_key(ref) > after]
                        + [ref for ref in rotating if sweep_key(ref) <= after])
        deferred = list(self.deferred_retries)
        candidates = (deferred + priority + rotating if self.deferred_first
                      else priority + rotating + deferred)
        # Keep the turn until its side reads, or all its candidates are skipped.
        turn_refs = set(deferred if self.deferred_first else priority + rotating)
        turn_read = False
        turn_pending = set(turn_refs)
        rotating_refs = set(rotating)
        last_tried = self.sweep_after
        self.sweep_after = None
        # Each cycle bounds reads by the batch size. Unreadable texts can leave
        # nothing queued; the next cycle resumes after them.
        try:
            for ref in candidates:
                if cycle["queued"] >= budget:
                    self.sweep_after = last_tried
                    self.queue_stop = "batch_queued"
                    break
                if reads >= read_limit or attempts >= 2 * read_limit:
                    self.sweep_after = last_tried
                    self.queue_stop = "read_limit"
                    break
                if not self.auto_queue_enabled:
                    self.sweep_after = last_tried
                    self.queue_stop = "auto_audit_off"
                    return None
                if self.state.queue_paused:
                    self.sweep_after = last_tried
                    return "queue_paused"
                article = store.article_for_polling(ref)
                if article is None:
                    turn_pending.discard(ref)
                    attempts += 1
                    last_tried = ref if ref in rotating_refs else last_tried
                    continue
                retry_at = self.state.article_fill_attempts.get(
                    (ref, article["url"]))
                if (retry_at is not None
                        and self.state.article_fill_clock() < retry_at):
                    cycle["unreadable"] += 1
                    turn_pending.discard(ref)
                    continue
                if not store.automatic_attempt_allowed(ref):
                    turn_pending.discard(ref)
                    continue
                attempts += 1
                identity = (ref, article["url"])
                failures = self.state.article_fill_failures.get(identity, 0)
                read_attempt = {}
                try:
                    refreshed, state = await self.own_read(
                        self.fill_archive_text, ref, article, refresh=True,
                        read_attempt=read_attempt)
                finally:
                    if read_attempt.get("attempted"):
                        reads += 1
                        last_tried = ref if ref in rotating_refs else last_tried
                        if ref in turn_refs:
                            turn_read = True
                        if ref in self.deferred_retries:
                            self.deferred_retries.pop(ref)
                            self.deferred_retries[ref] = None
                if not read_attempt.get("attempted"):
                    # A foreground fill can establish cooldown while we wait
                    # for its lock. This skip spends neither budget nor turn.
                    attempts -= 1
                    turn_pending.discard(ref)
                    cycle["unreadable"] += 1
                    continue
                if refreshed is None or not refreshed["content"].strip():
                    cycle["unreadable"] += 1
                    if ref in due_refs:
                        self.deferred_retries[ref] = None
                    if state in ARCHIVE_FAILURES:
                        # Stop on archive refusal; defer this retry next cycle.
                        self.sweep_after = last_tried
                        return state
                    continue
                async with self.state.article_lock:
                    if (self.model_signature is not None
                            and self.model_signature() != self.checked_models):
                        # Recheck assignments changed during the reads. This is
                        # the last await before submission; later checks hold.
                        reason = await self.model_reason()
                        if reason is not None:
                            self.sweep_after = last_tried
                            self.queue_stop = reason
                            return reason
                    # A manual audit or stop during the archive read ends the
                    # retry schedule; active work also blocks another attempt.
                    if not self.auto_queue_enabled:
                        self.sweep_after = last_tried
                        self.queue_stop = "auto_audit_off"
                        return None
                    if self.state.queue_paused:
                        self.sweep_after = last_tried
                        return "queue_paused"
                    if store.active_poll_runs() >= values.auto_audit_max_per_poll:
                        self.sweep_after = last_tried
                        self.queue_stop = "batch_running"
                        break
                    article = store.article_for_polling(ref)
                    if (article is None or article["category"] != "live"
                            or not article["content"].strip()
                            or not store.automatic_attempt_allowed(ref)):
                        continue
                    try:
                        try:
                            self.submit(None, "live", "poll", article_ref=ref)
                        except ArticleStoreError as error:
                            if error.code == "article_has_run":
                                continue
                            raise
                    except Exception:
                        # Saved data (for example an unusable date) may prevent
                        # a run. Count it, apply the read-failure cooldown and
                        # continue so it cannot block later candidates.
                        cycle["unreadable"] += 1
                        if ref in due_refs:
                            self.deferred_retries[ref] = None
                        # The refresh cleared the failure counter; retain
                        # earlier failures when saved data cannot be submitted.
                        archive_text_failed(
                            self.state, (ref, article["url"]),
                            previous_failures=(
                                failures if article["url"] == identity[1] else 0))
                        continue
                    self.deferred_retries.pop(ref, None)
                    cycle["queued"] += 1
        except (Exception, asyncio.CancelledError):
            self.sweep_after = last_tried
            raise
        finally:
            if deferred and (turn_read or not turn_pending):
                self.deferred_first = not self.deferred_first
        if self.queue_stop is None:
            # The loop ran out: either the last candidate filled the budget or
            # none remain.
            self.queue_stop = ("batch_queued" if cycle["queued"] >= budget
                               else "no_more_candidates")
            if self.queue_stop == "batch_queued":
                self.sweep_after = last_tried
        return None
