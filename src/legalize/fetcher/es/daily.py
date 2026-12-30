"""Spain-specific daily processing.

Processes BOE daily summaries (sumarios) and generates commits for new legislation.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import date, timedelta

import requests
from lxml import etree

from rich.console import Console

from legalize.committer.git_ops import GitRepo
from legalize.committer.message import build_commit_info
from legalize.config import Config
from legalize.fetcher.es.parser import hold_pending
from legalize.models import CommitType, NormStatus, ParsedNorm, Reform, TextState
from legalize.pipeline import SKIP_WEEKDAYS, _with_last_amendment, finalize_daily
from legalize.state.store import StateStore, resolve_dates_to_process
from legalize.transformer.markdown import render_norm_at_date
from legalize.transformer.slug import norm_to_filepath

console = Console()
logger = logging.getLogger(__name__)


def _parse_updated_ids(xml_data: bytes) -> list[str]:
    """BOE-IDs from the consolidated-updates listing, newest update first."""
    root = etree.fromstring(xml_data)
    if root.findtext("status/code") != "200":
        raise ValueError("BOE update index did not return status 200")
    items = list(root.iter("item"))
    # The BOE caps any answer at 10,000 items, with a 200 and no total.
    if len(items) >= 10_000:
        raise ValueError("BOE update index is truncated at 10,000 items")
    ids: list[str] = []
    for item in items:
        ref = (item.findtext("identificador") or "").strip()
        if ref and not ref.startswith("DOUE-"):
            ids.append(ref)
    return ids


def _updated_norms(client, start: date, end: date) -> list[str]:
    """Fail a day whose update index could not be read instead of losing reforms."""
    return _parse_updated_ids(client.get_updated(start, end))


def _stages(repo: GitRepo, grep: str) -> set[tuple[str, ...]]:
    """(Norm-Id, Source-Id, Source-Date, Effective-Date, Commencement) of the commits that match."""
    fields = "%x09".join(
        f"%(trailers:key={key},valueonly,separator=)"
        for key in ("Norm-Id", "Source-Id", "Source-Date", "Effective-Date", "Commencement")
    )
    history = repo._run(["log", f"--format={fields}%x00", f"--grep={grep}"], check=False)
    return {
        tuple(line.strip("\n").split("\t")) for line in history.split("\0") if line.count("\t") == 4
    }


def _taking_effect(repo: GitRepo, current_date: date) -> list[str]:
    """Laws with an announced amendment that is in force tomorrow and whose wording is not in.

    Nothing in the source says "this starts today": the BOE does not list the law
    as updated on that day. The commit that announced the amendment does.
    """
    recorded = _stages(repo, "^Effective-Date: ")
    done = {row[:4] for row in recorded if not row[4]}
    return sorted(
        {
            row[0]
            for row in recorded
            if row[4]
            and row[:4] not in done
            and row[3] <= (current_date + timedelta(days=1)).isoformat()
        }
    )


def _stage_key(reform: Reform) -> tuple[str, str, str]:
    return (
        reform.norm_id,
        reform.date.isoformat(),
        reform.effective_date.isoformat() if reform.effective_date else "",
    )


def _known_text(metadata, blocks: tuple, later: list[Reform], reform: Reform, today: date) -> tuple:
    """The blocks as they stand when ``reform`` is committed.

    Without the wording of the reforms this run commits after it. And with the
    act's own text whole: parts of it that start later are in the file since the
    act was published, and an amendment must not take them out.
    """
    unseen = {(r.norm_id, r.date, r.effective_date) for r in later}
    amends = reform.norm_id != metadata.identifier
    return tuple(
        replace(
            block,
            versions=tuple(
                replace(v, effective_date=v.publication_date)
                if amends and v.norm_id == metadata.identifier and v.in_force_from > today
                else v
                for v in block.versions
                if (v.norm_id, v.publication_date, v.effective_date) not in unseen
            ),
        )
        for block in blocks
    )


def _commit_norm(repo: GitRepo, norm: ParsedNorm, current_date: date) -> int:
    """Append source versions; an older backfill must never replace a newer HEAD."""
    metadata = norm.metadata
    path = norm_to_filepath(metadata)
    existing = repo.has_file(path)
    recorded = _stages(repo, f"^Norm-Id: {re.escape(metadata.identifier)}$")
    stages = {row[1:4] for row in recorded if not row[4]}
    announced = {row[1:4] for row in recorded if row[4]} - stages
    tomorrow = current_date + timedelta(days=1)
    lost = {stage for stage in announced if stage[2] <= tomorrow.isoformat()} - {
        _stage_key(reform) for reform in norm.reforms
    }
    if lost:
        raise ValueError(
            f"{metadata.identifier}: the source no longer has the announced {sorted(lost)}; reprocess this law"
        )
    published = [date.fromisoformat(day) for _, day, _ in stages | announced if day]
    head_date = max(published, default=date.min)
    previous = repo._run(["show", f"HEAD:{path}"], check=False) if existing else ""
    promoting = (
        'text_state: "as_enacted"' in previous and metadata.text_state is TextState.POINT_IN_TIME
    )
    blocks, applicable, held = hold_pending(
        metadata,
        tuple(
            replace(
                block,
                versions=tuple(v for v in block.versions if v.publication_date <= current_date),
            )
            for block in norm.blocks
        ),
        [reform for reform in norm.reforms if reform.date <= current_date],
        current_date,
    )
    if promoting:
        # Earlier commits truthfully retain the original gazette body they published.
        applicable = applicable[-1:]

    def missing(reform: Reform) -> bool:
        key = _stage_key(reform)
        return key not in stages and (promoting or (key[0], key[1], "") not in stages)

    commits = 0
    todo = [reform for reform in applicable if missing(reform)]
    for index, reform in enumerate(todo):
        starts_now = _stage_key(reform) in announced
        if head_date > current_date or (
            reform.date < head_date and not promoting and not starts_now
        ):
            raise ValueError(
                f"{metadata.identifier}: historical gap before published HEAD; reprocess this law before backfilling"
            )
        # An announced amendment joins the text as it is now, with every act published since.
        as_of = tomorrow if starts_now else reform.date
        markdown = render_norm_at_date(
            _with_last_amendment(metadata, reform),
            _known_text(metadata, blocks, todo[index + 1 :], reform, current_date),
            as_of,
            include_all=not existing,
            source_id=reform.norm_id,
            effective_date=as_of if starts_now else reform.effective_date or reform.date,
        )
        changed = repo.write_and_add(path, markdown)
        if not changed and promoting:
            continue
        commit_type = (
            CommitType.CORRECTION
            if promoting
            else (CommitType.REFORM if existing else CommitType.NEW)
        )
        info = build_commit_info(commit_type, metadata, reform, blocks, path, markdown)
        if repo.commit(info, allow_empty=True):
            commits += 1
            existing = True
            stages.add(_stage_key(reform))
            console.print(f"    [green]✓[/green] {info.subject}")
    for reform in held:
        if not existing or not missing(reform) or _stage_key(reform) in announced:
            continue
        if head_date > current_date:
            raise ValueError(
                f"{metadata.identifier}: {reform.norm_id} is older than published HEAD"
            )
        info = build_commit_info(
            CommitType.REFORM, metadata, reform, norm.blocks, path, "", pending=True
        )
        if repo.commit(info, allow_empty=True):
            commits += 1
            console.print(f"    [green]✓[/green] {info.subject} (from {reform.effective_date})")
    if not commits and head_date <= current_date:
        commits += _commit_repeal_in_effect(repo, norm, path, previous, applicable, blocks)
    return commits


# One entry of `references_subsequent`, as metadata._reference writes it:
# "SE DEROGA [210] BOE-A-2026-21081: , por Resolución…". 210 is SE DEROGA and
# 230 SE DEJA SIN EFECTO, the two relations the BOE files a whole repeal under.
_REPEALING_REFERENCE = re.compile(r"\[(?:210|230)\] (\S+?): ")


def _repealing_act(metadata) -> str | None:
    """The newest act the BOE's own analysis says repeals this one.

    Ordered by the id's (year, sequence), as metadata.last_amendment_of does:
    the BOE's order is unreliable. Partial repeals use the same codes, and in
    every stale law measured (legalize-es#9) they predate the total one.
    """
    # ponytail: sequences of two gazettes in the same year do not compare; it
    # needs a law repealed in part and in whole by different journals that year.
    refs = dict(metadata.extra).get("references_subsequent", "")
    return max(
        _REPEALING_REFERENCE.findall(refs),
        key=lambda act: tuple(int(n) for n in re.findall(r"\d+", act)[-2:]),
        default=None,
    )


def _commit_repeal_in_effect(
    repo: GitRepo,
    norm: ParsedNorm,
    path: str,
    previous: str,
    applicable: list[Reform],
    blocks: tuple,
) -> int:
    """Commit a repeal on the day the source says it takes effect.

    A repeal announced with a later effective date publishes its act while the
    BOE still says ``estatus_derogacion: N``. On the effective date the BOE flips
    it to ``S`` and lists the law as updated again, but there is no new version,
    so nothing above commits and the law stayed ``in_force`` (legalize-es#9).

    The commit is that act taking effect: its Source-Id, its publication date
    when the text carries a version of it, and the source's ``fecha_derogacion``
    as Effective-Date. An act with no version — an autonomous law the BOE has
    not republished yet — has no publication date here, so per SPEC §Dates the
    commit goes without Source-Date rather than with a guessed one.
    """
    metadata = norm.metadata
    head = re.search(r'^status: "([^"]*)"$', previous, re.M)
    repeal_date = dict(metadata.extra).get("repeal_date")
    if (
        metadata.status is not NormStatus.REPEALED
        or head is None
        or head[1] == metadata.status.value
        or not repeal_date
    ):
        return 0
    act = _repealing_act(metadata)
    if act is None:
        logger.warning("%s: repealed, but the source names no repealing act", metadata.identifier)
        return 0
    effective = date.fromisoformat(repeal_date)
    reform = next(
        (r for r in reversed(applicable) if r.norm_id == act),
        Reform(effective, act, (), has_source_date=False),
    )
    reform = replace(reform, effective_date=effective)
    markdown = render_norm_at_date(
        _with_last_amendment(metadata, reform),
        blocks,
        reform.date,
        source_id=act,
        effective_date=effective,
    )
    repo.write_and_add(path, markdown)
    info = build_commit_info(CommitType.REPEAL, metadata, reform, blocks, path, markdown)
    if not repo.commit(info):
        return 0
    console.print(f"    [green]✓[/green] {info.subject}")
    return 1


def _commit_reforms(
    client, repo: GitRepo, start: date, current_date: date, errors: list[str]
) -> int:
    """Consolidation can both update a law and introduce one missing from the corpus."""
    from legalize.fetcher.es.fetch import fetch_norm

    try:
        identifiers = _updated_norms(client, start, current_date)
    except (requests.RequestException, etree.XMLSyntaxError, ValueError):
        errors.append(f"Error listing updated norms for {current_date}")
        logger.error(errors[-1], exc_info=True)
        return 0
    commits = 0
    for norm_id in dict.fromkeys([*identifiers, *_taking_effect(repo, current_date)]):
        try:
            commits += _commit_norm(repo, fetch_norm(client, norm_id, force=True), current_date)
        except (requests.RequestException, ValueError, OSError):
            errors.append(f"Error processing updated norm {norm_id}")
            logger.error(errors[-1], exc_info=True)
    return commits


def daily(
    config: Config,
    target_date: date | None = None,
    dry_run: bool = False,
    since: date | None = None,
) -> int:
    """Daily processing: process BOE summary/summaries."""
    from legalize.fetcher.cache import FileCache
    from legalize.fetcher.es.client import BOEClient
    from legalize.fetcher.es.config import BOEConfig, ScopeConfig
    from legalize.fetcher.es.fetch import fetch_norm
    from legalize.fetcher.es.diary import ExcludedDiary, record_exclusion
    from legalize.storage import save_structured_json
    from legalize.fetcher.es.sumario import parse_summary

    cc = config.get_country("es")
    source = cc.source
    boe_config = BOEConfig(
        base_url=source.get("base_url", BOEConfig.base_url),
        requests_per_second=source.get("requests_per_second", BOEConfig.requests_per_second),
        request_timeout=source.get("request_timeout", BOEConfig.request_timeout),
        max_retries=source.get("max_retries", BOEConfig.max_retries),
    )
    scope = ScopeConfig(
        ranks=source.get("rangos", []),
        fixed_norms=source.get("normas_fijas", []),
    )
    cache = FileCache(cc.cache_dir)
    state = StateStore(cc.state_path)
    state.load()

    dates_to_process = resolve_dates_to_process(
        state,
        cc.repo_path,
        target_date,
        skip_weekdays=SKIP_WEEKDAYS["es"],
        since=since,
    )
    if dates_to_process is None:
        console.print("[yellow]No last summary found. Use --date or run bootstrap.[/yellow]")
        return 0
    if not dates_to_process:
        console.print("[green]Nothing to process — up to date[/green]")
        return 0

    console.print(f"[bold]Daily — processing {len(dates_to_process)} day(s)[/bold]")

    repo = GitRepo(cc.repo_path, config.git.committer_name, config.git.committer_email)
    commits_created = 0
    errors: list[str] = []

    with BOEClient(boe_config, cache) as client:
        for current_date in dates_to_process:
            console.print(f"\n  [bold]{current_date}[/bold]")

            # Amendments first, and before the summary is even fetched: they are the
            # source's own list of what changed, so a day with no summary (or a failed
            # one) must not skip them. The window reaches back one day to cover the
            # Sunday the BOE consolidates on and this schedule never runs; re-seeing a
            # norm is a no-op, the Source-Id guard drops it.
            if not dry_run:
                commits_created += _commit_reforms(
                    client,
                    repo,
                    current_date - timedelta(days=1),
                    current_date,
                    errors,
                )

            try:
                xml_data = client.get_sumario(current_date)
                dispositions = parse_summary(xml_data, scope)
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code == 404:
                    state.finish_day(current_date, errors)
                    continue
                msg = f"Error fetching summary for {current_date}"
                logger.error(msg, exc_info=True)
                errors.append(msg)
                continue
            except (requests.RequestException, etree.XMLSyntaxError, ValueError):
                msg = f"Error fetching summary for {current_date}"
                logger.error(msg, exc_info=True)
                errors.append(msg)
                continue

            if not dispositions:
                console.print("    No dispositions in scope")
                state.finish_day(current_date, errors)
                continue

            console.print(f"    {len(dispositions)} dispositions in scope")

            for disp in dispositions:
                if dry_run:
                    console.print(f"    [dim]{disp.id_boe} — {disp.title[:60]}...[/dim]")
                    continue

                try:
                    norm = fetch_norm(client, disp.id_boe)
                    save_structured_json(cc.data_dir, norm)
                    commits_created += _commit_norm(repo, norm, current_date)
                except ExcludedDiary as exc:
                    record_exclusion(cc.data_dir, exc)
                    console.print(f"    [dim]{exc}[/dim]")
                except (requests.RequestException, ValueError, OSError):
                    msg = f"Error processing {disp.id_boe}"
                    logger.error(msg, exc_info=True)
                    errors.append(msg)

            state.finish_day(current_date, errors)

    return finalize_daily(
        repo,
        state,
        dates_to_process,
        commits_created,
        errors,
        dry_run=dry_run,
        push=config.git.push,
    )
