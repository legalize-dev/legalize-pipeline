"""A BOE publication can introduce several independently effective versions."""

import subprocess
from dataclasses import replace
from datetime import date

import pytest

from legalize.config import Config, CountryConfig
from legalize.fetcher.es.parser import extract_reforms
from legalize.models import Block, Paragraph, Version, ParsedNorm, Reform, TextState
from legalize.pipeline import commit_all_fast, commit_one
from legalize.storage import load_norma_from_json, save_structured_json
from legalize.transformer.markdown import render_norm_at_date
from tests.test_es_source_fidelity import parsed


def test_diary_promotion_is_idempotent_and_backfill_cannot_replace_head(tmp_path):
    from legalize.committer.git_ops import GitRepo
    from legalize.fetcher.es.daily import _commit_norm

    metadata = replace(
        parsed("sample-constitution").metadata,
        publication_date=date(2020, 1, 1),
        text_state=TextState.AS_ENACTED,
    )
    original = Version(
        metadata.identifier,
        date(2020, 1, 1),
        date(2020, 1, 1),
        (Paragraph("parrafo", "Original body"),),
    )
    changed = Version(
        "BOE-A-2021-1",
        date(2021, 1, 1),
        date(2021, 1, 1),
        (Paragraph("parrafo", "Consolidated body"),),
    )
    diary = ParsedNorm(
        metadata,
        (Block("x", "precepto", "Article", (original,)),),
        (
            Reform(original.publication_date, original.norm_id, ()),
            Reform(changed.publication_date, changed.norm_id, ()),
        ),
    )
    repo = GitRepo(tmp_path / "repo", "Legalize", "legalize@legalize.dev")
    repo.init()
    assert _commit_norm(repo, diary, date(2022, 1, 1)) == 2
    blocks = (replace(diary.blocks[0], versions=(original, changed)),)
    consolidated = ParsedNorm(
        replace(metadata, text_state=TextState.POINT_IN_TIME),
        blocks,
        tuple(extract_reforms(blocks)),
    )
    assert _commit_norm(repo, consolidated, date(2022, 1, 1)) == 1
    assert _commit_norm(repo, consolidated, date(2022, 1, 1)) == 0
    head = repo._run(["rev-parse", "HEAD"])
    gap = Reform(date(2020, 6, 1), "BOE-A-2020-10", (), effective_date=date(2020, 6, 1))
    with pytest.raises(ValueError, match="historical gap"):
        _commit_norm(repo, replace(consolidated, reforms=(gap,)), date(2020, 12, 1))
    assert repo._run(["rev-parse", "HEAD"]) == head


def test_projected_wording_does_not_become_operative_before_being_superseded(tmp_path):
    norm = parsed("sample-code")
    cached = load_norma_from_json(save_structured_json(tmp_path, norm))
    block = next(block for block in cached.blocks if block.id == "art56")
    projected = next(v for v in block.versions if v.norm_id == "BOE-A-2015-7391")
    assert projected.effective_date is None
    assert projected.superseded_before_commencement
    reform = next(
        r
        for r in extract_reforms(cached.blocks)
        if r.norm_id == projected.norm_id and r.effective_date is None
    )
    assert reform.change_note
    content = render_norm_at_date(
        cached.metadata, (block,), reform.date, source_id=reform.norm_id, effective_date=reform.date
    )
    assert "deficiencias o anomalías psíquicas" in content
    assert "deficiencias mentales, intelectuales o sensoriales" not in content
    assert 'last_updated: "1981-08-09"' in content
    assert 'text_state: "current"' not in content


def test_unresolved_effective_date_is_omitted_instead_of_invented(tmp_path):
    norm = parsed("sample-constitution")
    blocks = (
        Block(
            "x",
            "precepto",
            "Article",
            (Version("X", date(2020, 1, 1), None, (Paragraph("parrafo", "Source wording"),)),),
        ),
    )
    content = render_norm_at_date(
        norm.metadata, blocks, date(2020, 1, 1), source_id="X", effective_date=date(2020, 1, 1)
    )
    assert "last_updated:" not in content
    assert 'effective_date_unknown_blocks: "x"' in content
    assert "Source wording" in content


@pytest.mark.parametrize("mode", ["single", "fast", "daily"])
def test_delayed_reform_does_not_absorb_its_later_repeal(tmp_path, mode):
    from legalize.committer.git_ops import GitRepo
    from legalize.fetcher.es.daily import _commit_norm

    norm = parsed("sample-constitution")
    original = Version(
        norm.metadata.identifier,
        date(2026, 9, 30),
        date(2026, 10, 1),
        (Paragraph("parrafo", "Original wording"),),
    )
    amendment = Version(
        "BOE-A-2026-20385",
        date(2026, 10, 1),
        date(2026, 10, 2),
        (Paragraph("parrafo", "Amended wording"),),
    )
    repeal = Version(
        "BOE-A-2026-20526",
        date(2026, 10, 2),
        date(2026, 10, 2),
        (Paragraph("parrafo", "Restored wording"),),
    )
    blocks = (
        Block("a10", "precepto", "Article 10", (original, amendment, repeal)),
        Block(
            "a2",
            "precepto",
            "Article 2",
            (
                replace(original, paragraphs=(Paragraph("parrafo", "Unrelated original"),)),
                replace(repeal, paragraphs=(Paragraph("parrafo", "Unrelated restored"),)),
            ),
        ),
    )
    norm = replace(norm, blocks=blocks, reforms=tuple(extract_reforms(blocks)))
    data, repo_path = tmp_path / "data", tmp_path / "repo"
    save_structured_json(data, norm)
    config = Config(countries={"es": CountryConfig(data_dir=str(data), repo_path=str(repo_path))})
    repo = GitRepo(repo_path, "Legalize", "legalize@legalize.dev")
    if mode == "daily":
        repo.init()
        assert _commit_norm(repo, norm, date(2026, 10, 3)) == 3
    elif mode == "single":
        assert commit_one(config, "es", norm.metadata.identifier) == 3
    else:
        assert commit_all_fast(config, "es") == 3

    law = next((repo_path / "es").rglob("*.md")).relative_to(repo_path)
    amendment_sha = repo._run(["log", "--format=%H", "--grep=^Source-Id: BOE-A-2026-20385$"])
    repeal_sha = repo._run(["log", "--format=%H", "--grep=^Source-Id: BOE-A-2026-20526$"])
    amended = repo._run(["show", f"{amendment_sha}:{law}"])
    restored = repo._run(["show", f"{repeal_sha}:{law}"])
    assert "Amended wording" in amended
    assert "Unrelated original" in amended
    assert "Restored wording" not in amended
    assert "Unrelated restored" not in amended
    assert "Restored wording" in restored and "Unrelated restored" in restored
    assert "Amended wording" not in restored
    assert 'last_updated: "2026-10-02"' in amended


@pytest.mark.parametrize("committer", [commit_one, commit_all_fast])
def test_staged_commencement_survives_storage_and_idempotent_commits(tmp_path, committer):
    norm = parsed("sample-constitution")
    identifier = norm.metadata.identifier
    versions = (
        Version(identifier, date(2020, 1, 1), date(2020, 1, 2), (Paragraph("parrafo", "First"),)),
        Version(
            "BOE-A-2021-1", date(2021, 1, 1), date(2021, 2, 1), (Paragraph("parrafo", "Second"),)
        ),
        Version(
            "BOE-A-2021-1", date(2021, 1, 1), date(2021, 3, 1), (Paragraph("parrafo", "Third"),)
        ),
    )
    blocks = (Block("a1", "precepto", "Article 1", versions),)
    norm = replace(norm, blocks=blocks, reforms=tuple(extract_reforms(blocks)))
    data, repo = tmp_path / "data", tmp_path / "repo"
    cached = load_norma_from_json(save_structured_json(data, norm))
    assert cached.reforms == norm.reforms
    config = Config(countries={"es": CountryConfig(data_dir=str(data), repo_path=str(repo))})

    def run():
        return (
            committer(config, "es", identifier)
            if committer is commit_one
            else committer(config, "es")
        )

    assert run() == 3
    run()
    law = next((repo / "es").rglob("*.md"))
    shas = subprocess.check_output(
        ["git", "-C", str(repo), "log", "--reverse", "--format=%H", "--", str(law)], text=True
    ).splitlines()
    assert len(shas) == 3
    for sha, expected, effective in zip(
        shas, ("First", "Second", "Third"), ("2020-01-02", "2021-02-01", "2021-03-01"), strict=True
    ):
        content = subprocess.check_output(
            ["git", "-C", str(repo), "show", f"{sha}:{law.relative_to(repo)}"], text=True
        )
        message = subprocess.check_output(
            ["git", "-C", str(repo), "show", "-s", "--format=%B", sha], text=True
        )
        assert f'last_updated: "{effective}"' in content
        assert f"\n{expected}\n" in content
        assert f"Effective-Date: {effective}" in message
        assert f"Source-Date: {'2020-01-01' if expected == 'First' else '2021-01-01'}" in message


def test_delayed_stage_retains_intervening_effective_reforms():
    norm = parsed("sample-constitution")
    deferred = Version(
        "early", date(2020, 1, 1), date(2022, 1, 1), (Paragraph("parrafo", "Deferred stage"),)
    )
    intervening = Version(
        "later", date(2021, 1, 1), date(2021, 1, 2), (Paragraph("parrafo", "Already effective"),)
    )
    blocks = (
        Block("a1", "precepto", "Article 1", (deferred,)),
        Block("a2", "precepto", "Article 2", (intervening,)),
    )
    content = render_norm_at_date(
        norm.metadata,
        blocks,
        deferred.publication_date,
        source_id=deferred.norm_id,
        effective_date=deferred.effective_date,
    )
    assert "Deferred stage" in content
    assert "Already effective" in content


@pytest.mark.parametrize("act", ["BOE-A-2026-13031", "DOGC-f-2026-90247"])
def test_repeal_taking_effect_later_is_committed_when_the_source_flips_status(tmp_path, act):
    """legalize-es#9: the repealing act lands before its effective date, while the
    BOE still says in force; the flip arrives later with no new version. A DOGC
    act is one the consolidated text carries no version of."""
    from legalize.committer.git_ops import GitRepo
    from legalize.fetcher.es.daily import _commit_norm
    from legalize.models import CommitType, NormStatus

    norm = parsed("sample-constitution")
    original = Version(
        norm.metadata.identifier,
        date(2020, 1, 1),
        date(2020, 1, 2),
        (Paragraph("parrafo", "Body"),),
    )
    partial = Version(
        "BOE-A-2017-7353", date(2017, 3, 30), date(2017, 3, 31), (Paragraph("parrafo", "Art. 8"),)
    )
    announced = Version(
        "BOE-A-2026-13031",
        date(2026, 6, 16),
        date(2026, 6, 17),
        (Paragraph("parrafo", "Norma derogada, con efectos de 2 de noviembre"),),
    )
    versions = (original, partial) + ((announced,) if act.startswith("BOE") else ())
    blocks = (Block("a1", "precepto", "Article 1", versions),)
    refs = (
        f"SE DEROGA [210] {act}: , con los efectos indicados, por Ley 1/2026 | "
        "SE DEROGA [210] BOE-A-2017-7353: el art. 8.1, por Ley 5/2017"
    )
    in_force = replace(
        norm,
        metadata=replace(
            norm.metadata,
            status=NormStatus.IN_FORCE,
            extra=(("repeal_date", "2026-11-02"), ("references_subsequent", refs)),
        ),
        blocks=blocks,
        reforms=tuple(extract_reforms(blocks)),
    )
    repo = GitRepo(tmp_path / "repo", "Legalize", "legalize@legalize.dev")
    repo.init()
    published = _commit_norm(repo, in_force, date(2026, 6, 16))
    # Listed again while nothing changed: no commit.
    assert _commit_norm(repo, in_force, date(2026, 10, 1)) == 0

    repealed = replace(in_force, metadata=replace(in_force.metadata, status=NormStatus.REPEALED))
    assert _commit_norm(repo, repealed, date(2026, 11, 2)) == 1
    assert _commit_norm(repo, repealed, date(2026, 11, 3)) == 0

    law = next((tmp_path / "repo" / "es").rglob("*.md")).relative_to(tmp_path / "repo")
    message = repo._run(["log", "-1", "--format=%B"])
    content = repo._run(["show", f"HEAD:{law}"])
    before = repo._run(["show", f"HEAD~1:{law}"])
    assert published == len(versions)
    assert message.startswith(f"[{CommitType.REPEAL.value}]")
    assert f"Source-Id: {act}" in message
    assert "Effective-Date: 2026-11-02" in message
    if act.startswith("BOE"):
        assert "Source-Date: 2026-06-16" in message
    else:
        # No version, so no publication date: no Source-Date rather than a guess.
        assert "Source-Date:" not in message
    assert 'status: "repealed"' in content and 'status: "in_force"' in before
    assert content.split("\n---", 1)[1] == before.split("\n---", 1)[1]


def _amended(*blocks: Block) -> ParsedNorm:
    norm = parsed("sample-constitution")
    return replace(norm, blocks=blocks, reforms=tuple(extract_reforms(blocks)))


def _wording(act: str, published: date, effective: date, text: str) -> Version:
    return Version(act, published, effective, (Paragraph("parrafo", text),))


def _head(repo, norm: ParsedNorm) -> str:
    from legalize.transformer.slug import norm_to_filepath

    return repo._run(["show", f"HEAD:{norm_to_filepath(norm.metadata)}"])


def test_the_wording_published_last_is_the_one_in_force():
    """LGSS art. 282: Congress rejected RDL 7/2023, whose wording was due on
    2024-06-01, and two later acts rewrote the article before that day."""
    norm = _amended(
        Block(
            "a282",
            "precepto",
            "Artículo 282",
            (
                _wording("BOE-A-2015-11724", date(2015, 10, 31), date(2016, 1, 2), "Original"),
                _wording("BOE-A-2023-25759", date(2023, 12, 20), date(2024, 6, 1), "Rejected"),
                _wording("BOE-A-2024-664", date(2024, 1, 12), date(2024, 1, 12), "Restored"),
                _wording("BOE-A-2024-10235", date(2024, 5, 22), date(2024, 5, 23), "In force"),
            ),
        )
    )
    texts = [
        render_norm_at_date(
            norm.metadata,
            norm.blocks,
            reform.date,
            source_id=reform.norm_id,
            effective_date=reform.effective_date,
        )
        for reform in norm.reforms
    ]
    assert [r.norm_id for r in norm.reforms][-1] == "BOE-A-2023-25759"
    assert not any("Rejected" in text for text in texts)
    assert "Restored" in texts[1] and "In force" in texts[2] and "In force" in texts[3]


def test_deferred_amendment_waits_for_its_day_and_outlives_the_reforms_in_between(tmp_path):
    """LGSS art. 173: published 2026-10-21 for 2026-12-01, it entered in October
    and the next reform, of another article, took it out for good."""
    from legalize.committer.git_ops import GitRepo
    from legalize.fetcher.es.daily import _commit_norm, _taking_effect

    act = parsed("sample-constitution").metadata.identifier
    original = _wording(act, date(2015, 10, 31), date(2016, 1, 2), "Original 173")
    norm = _amended(
        Block(
            "a173",
            "precepto",
            "Artículo 173",
            (
                original,
                _wording("BOE-A-2026-21872", date(2026, 10, 21), date(2026, 12, 1), "December 173"),
            ),
        ),
        Block(
            "a71",
            "precepto",
            "Artículo 71",
            (
                replace(original, paragraphs=(Paragraph("parrafo", "Original 71"),)),
                _wording("BOE-A-2026-23604", date(2026, 11, 11), date(2026, 11, 12), "New 71"),
            ),
        ),
        # Published on the eve for the same day: a later act, so a later commit.
        Block(
            "a9",
            "precepto",
            "Artículo 9",
            (_wording("BOE-A-2026-24999", date(2026, 11, 30), date(2026, 12, 1), "Eve 9"),),
        ),
    )
    repo = GitRepo(tmp_path / "repo", "Legalize", "legalize@legalize.dev")
    repo.init()

    assert _commit_norm(repo, norm, date(2026, 10, 21)) == 2
    assert "Original 173" in _head(repo, norm)
    message = repo._run(["log", "-1", "--format=%B"])
    assert "Effective-Date: 2026-12-01\nCommencement: pending" in message
    assert _commit_norm(repo, norm, date(2026, 10, 22)) == 0

    assert _commit_norm(repo, norm, date(2026, 11, 11)) == 1
    assert "Original 173" in _head(repo, norm) and "New 71" in _head(repo, norm)
    assert _taking_effect(repo, date(2026, 11, 29)) == []

    assert _taking_effect(repo, date(2026, 11, 30)) == [act]
    assert _commit_norm(repo, norm, date(2026, 11, 30)) == 2
    text = _head(repo, norm)
    assert "December 173" in text and "New 71" in text and "Eve 9" in text
    assert "Original 173" not in text
    last_two = repo._run(["log", "-2", "--format=%B"])
    assert "Commencement" not in last_two
    assert last_two.index("BOE-A-2026-24999") < last_two.index("BOE-A-2026-21872")
    assert _taking_effect(repo, date(2026, 12, 3)) == []
    assert _commit_norm(repo, norm, date(2026, 12, 3)) == 0


def test_a_missed_run_catches_up_with_the_announced_wording(tmp_path):
    from legalize.committer.git_ops import GitRepo
    from legalize.fetcher.es.daily import _commit_norm, _taking_effect

    act = parsed("sample-constitution").metadata.identifier
    original = _wording(act, date(2020, 1, 1), date(2020, 1, 2), "Original")
    deferred = _wording("BOE-A-2026-1", date(2026, 10, 1), date(2026, 12, 1), "Deferred")
    norm = _amended(Block("a1", "precepto", "Artículo 1", (original, deferred)))
    repo = GitRepo(tmp_path / "repo", "Legalize", "legalize@legalize.dev")
    repo.init()
    assert _commit_norm(repo, norm, date(2026, 10, 1)) == 2
    assert _taking_effect(repo, date(2026, 12, 5)) == [act]
    assert _commit_norm(repo, norm, date(2026, 12, 5)) == 1
    assert "Deferred" in _head(repo, norm)


def test_an_announced_wording_the_source_drops_is_an_error_not_a_silence(tmp_path):
    from legalize.committer.git_ops import GitRepo
    from legalize.fetcher.es.daily import _commit_norm

    act = parsed("sample-constitution").metadata.identifier
    original = _wording(act, date(2020, 1, 1), date(2020, 1, 2), "Original")
    deferred = _wording("BOE-A-2026-1", date(2026, 10, 1), date(2026, 12, 1), "Deferred")
    repo = GitRepo(tmp_path / "repo", "Legalize", "legalize@legalize.dev")
    repo.init()
    block = Block("a1", "precepto", "Artículo 1", (original, deferred))
    assert _commit_norm(repo, _amended(block), date(2026, 10, 1)) == 2
    dropped = _amended(replace(block, versions=(original,)))
    assert _commit_norm(repo, dropped, date(2026, 11, 29)) == 0
    with pytest.raises(ValueError, match="no longer has the announced"):
        _commit_norm(repo, dropped, date(2026, 11, 30))


def test_an_amendment_keeps_the_original_text_that_has_not_started(tmp_path):
    """BOE-A-2026-18283: amended in December, it lost the articles due in January."""
    from legalize.committer.git_ops import GitRepo
    from legalize.fetcher.es.daily import _commit_norm

    act = parsed("sample-constitution").metadata.identifier
    norm = _amended(
        Block(
            "a1",
            "precepto",
            "Artículo 1",
            (
                _wording(act, date(2026, 7, 10), date(2026, 7, 11), "First article"),
                _wording("BOE-A-2026-9", date(2026, 12, 23), date(2026, 12, 23), "Amended"),
            ),
        ),
        Block(
            "a2",
            "precepto",
            "Artículo 2",
            (_wording(act, date(2026, 7, 10), date(2027, 1, 10), "Second article"),),
        ),
    )
    repo = GitRepo(tmp_path / "repo", "Legalize", "legalize@legalize.dev")
    repo.init()
    assert _commit_norm(repo, norm, date(2026, 7, 10)) == 2
    assert "Second article" in _head(repo, norm)
    assert _commit_norm(repo, norm, date(2026, 12, 23)) == 1
    assert "Amended" in _head(repo, norm) and "Second article" in _head(repo, norm)


@pytest.mark.parametrize("fast", [False, True])
def test_a_rebuild_leaves_pending_wording_out_of_head(tmp_path, fast):
    from datetime import timedelta

    from legalize.committer.git_ops import GitRepo
    from legalize.fetcher.es.daily import _commit_norm, _taking_effect

    today = date.today()
    starts = today + timedelta(days=60)
    act = parsed("sample-constitution").metadata.identifier
    norm = _amended(
        Block(
            "a1",
            "precepto",
            "Artículo 1",
            (
                _wording(act, date(2020, 1, 1), date(2020, 1, 2), "Original"),
                _wording("BOE-A-2026-1", today - timedelta(days=9), starts, "Not yet"),
            ),
        ),
        # The law's own late part must not drag the pending wording in with it.
        Block(
            "a2",
            "precepto",
            "Artículo 2",
            (_wording(act, date(2020, 1, 1), starts + timedelta(days=9), "Own late part"),),
        ),
    )
    data, repo_path = tmp_path / "data", tmp_path / "repo"
    save_structured_json(data, norm)
    config = Config(countries={"es": CountryConfig(data_dir=str(data), repo_path=str(repo_path))})
    assert (commit_all_fast(config, "es") if fast else commit_one(config, "es", act)) == 3
    repo = GitRepo(repo_path, "Legalize", "legalize@legalize.dev")
    text = _head(repo, norm)
    assert "Original" in text and "Own late part" in text and "Not yet" not in text
    assert "Commencement: pending" in repo._run(["log", "-1", "--format=%B"])

    # And the daily picks it up from there.
    assert _taking_effect(repo, starts) == [act]
    assert _commit_norm(repo, norm, starts) == 1
    assert "Not yet" in _head(repo, norm) and "Own late part" in _head(repo, norm)
