"""파이프라인 조립 — `run.analyze`, `run._dedupe`.

각 계층은 따로 테스트되지만, 이 계층들이 **어떤 순서로** 조립되는지는
`run.py`에만 있었고 테스트가 없었다. 그 공백에서 실제 결함이 나왔다:
직군 필터를 상용구 판정보다 먼저 걸어 회사당 표본이 2건으로 떨어졌고,
본문이 4.8KB인 공고의 요구 스킬이 0개가 되었다.

여기서 지키는 것은 계층 자체가 아니라 조립 순서다.
"""
import re
import urllib.error
from datetime import date

import pytest

import run
from analyze.recommend import INFLEARN
from collect.schema import CompanyProfile, Posting
from report.course_notion import CourseSyncResult
from report.dashboard import SkillSyncResult

FETCHED = "2026-09-09T00:00:00+09:00"

#: 모든 공고에 붙는 회사 소개. 상용구로 걸려야 한다.
BOILER = "<p>우리 회사는 고객 감동을 실현하기 위해 존재하는 회사입니다</p>"


def posting(source_id, title, body, company="테스트커머스", source="board", company_id=None):
    return Posting(
        source=source,
        source_id=source_id,
        company=company,
        title=title,
        location="서울",
        url=f"https://example.com/{source_id}",
        body_html=body,
        posted_at="2026-09-01T10:00:00+09:00",
        fetched_at=FETCHED,
        company_id=company_id,
    )


class TestBoilerplateSampleIsTakenBeforeFiltering:
    """상용구 판정은 직군 필터 '이전' 전체 공고로 해야 한다."""

    @pytest.fixture
    def postings(self):
        # 데이터 직군 2건 + 무관 공고 6건. 필터를 먼저 걸면 표본이 2건이 되고,
        # 그 표본에서는 각 공고의 유일한 자격요건까지 상용구로 잡힌다.
        data_roles = [
            posting("1", "데이터 분석가", BOILER + "<p>SQL 과 Python 활용 경험이 필요합니다</p>"),
            posting("2", "Data Analyst", BOILER + "<p>Tableau 대시보드 구축 경험이 필요합니다</p>"),
        ]
        others = [
            posting(str(i), f"영업관리 {i}", BOILER + f"<p>영업 경험 {i}년 이상이 필요합니다</p>")
            for i in range(3, 9)
        ]
        return data_roles + others

    def test_required_skills_survive_a_small_filtered_cohort(self, postings):
        rows = run.analyze(postings)
        assert len(rows) == 2
        assert all(row.gap.matched or row.gap.missing for row in rows), (
            "필터 이후 표본으로 상용구를 판정하면 자격요건이 통째로 지워진다"
        )

    def test_company_boilerplate_is_still_removed(self, postings):
        """표본을 넓힌 대가로 상용구 제거가 약해지면 안 된다."""
        rows = run.analyze(postings)
        # 회사 소개 문단에는 스킬이 없으므로, 제거 여부는 스킬 집합으로 본다.
        by_title = {r.posting.title: r for r in rows}
        # 보유 여부는 개인 설정에 달렸다. 요구 스킬로 남았는지만 본다.
        def required(title):
            gap = by_title[title].gap
            return set(gap.matched) | set(gap.missing)

        assert "sql" in required("데이터 분석가")
        assert "tableau" in required("Data Analyst")

    def test_two_postings_from_one_company_keep_their_skills(self):
        """표본이 2건뿐이면 아무것도 상용구로 단정하지 않는다."""
        rows = run.analyze(
            [
                posting("1", "데이터 분석가", "<p>SQL 과 Python 활용 경험이 필요합니다</p>"),
                posting("2", "Data Analyst", "<p>Tableau 대시보드 구축 경험이 필요합니다</p>"),
            ]
        )
        assert all(row.gap.matched or row.gap.missing for row in rows)


class TestFiltering:
    def test_developer_and_unrelated_roles_are_dropped(self):
        """개발·연구직과 무관 직군은 남지 않는다(2026-09-09 결정)."""
        rows = run.analyze(
            [
                posting("1", "Data Engineer", "<p>Airflow 와 Spark 경험</p>"),
                posting("2", "데이터 분석가", "<p>SQL 경험</p>"),
                posting("3", "영업관리", "<p>영업 경험</p>"),
                posting("4", "Machine Learning Engineer", "<p>PyTorch 경험</p>"),
            ]
        )
        assert [r.posting.source_id for r in rows] == ["2"]

    def test_senior_titles_are_dropped(self):
        rows = run.analyze(
            [
                posting("1", "Director of Data Analytics", "<p>SQL 경험</p>"),
                posting("2", "Senior Data Analyst", "<p>SQL 경험</p>"),
                posting("3", "데이터 분석가", "<p>SQL 경험</p>"),
            ]
        )
        assert [r.posting.source_id for r in rows] == ["3"]

    def test_numeric_experience_beats_the_title(self):
        """숫자를 주는 소스는 제목보다 그것을 믿는다."""
        import dataclasses

        junior_title = posting("1", "데이터 분석가", "<p>SQL 경험</p>")
        senior_by_years = dataclasses.replace(junior_title, experience_min=5)
        assert run.analyze([senior_by_years]) == ()
        assert len(run.analyze([junior_title])) == 1


    def test_required_years_in_the_body_exclude_a_plain_title(self):
        """숫자를 안 주는 소스가 있다. 제목이 평범해도 본문
        자격요건이 '5년 이상'이면 신입 대상이 아니다(쿠팡 7건 전부가 이 경우였다)."""
        experienced = posting(
            "1", "[Coupang] Business Analyst",
            "<h3>자격 요건</h3><ul><li>최소 5년 이상의 데이터 분석 경험</li><li>SQL</li></ul>",
        )
        assert run.analyze([experienced]) == ()

    def test_years_under_preferred_do_not_exclude(self):
        open_to_juniors = posting(
            "1", "데이터 분석가",
            "<h3>자격 요건</h3><ul><li>SQL 사용 경험</li></ul>"
            "<h3>우대 사항</h3><ul><li>3년 이상 이커머스 분석 경력</li></ul>",
        )
        assert len(run.analyze([open_to_juniors])) == 1


class TestTargetCompanyTracks:
    """대상 회사 공고에서만 마케팅, SCM, 데이터 엔지니어를 연다(2026-09-21).

    회사를 알아보는 일이 직군 판정보다 먼저여야 한다. 거꾸로면 대상 회사
    공채가 직군 필터에서 먼저 버려진다.
    """

    def _gongchae(self, source_id, company):
        import dataclasses

        return dataclasses.replace(
            posting(source_id, "2026 하반기 신입사원 채용 #공채", "<p>세부 직무별 모집</p>", company=company),
            departments=("MD", "SCM", "디자인"),
        )

    def test_target_company_tracks_pass(self):
        rows = run.analyze([self._gongchae("1", "쿠팡"), self._gongchae("2", "테스트커머스")])
        assert [r.posting.source_id for r in rows] == ["1"]
        assert rows[0].company.name == "쿠팡"

    def test_entry_level_data_engineer_at_a_target_company(self):
        rows = run.analyze([
            posting("1", "데이터 엔지니어 (신입)", "<p>SQL, Python 경험</p>", company="쿠팡"),
            posting("2", "데이터 엔지니어 (신입)", "<p>SQL, Python 경험</p>"),
        ])
        assert [r.posting.source_id for r in rows] == ["1"]

    def test_seniority_still_applies_to_tracks(self):
        import dataclasses

        senior = dataclasses.replace(
            posting("1", "데이터 엔지니어", "<p>Spark</p>", company="쿠팡"), experience_min=5
        )
        assert run.analyze([senior]) == ()


class TestRoleUnstatedDrives:
    """직무를 적지 않은 공채는 버리지 않고 '확인 필요'로 남긴다(2026-11-01).

    직무 표가 이미지에만 있으면 제목과 부서에 직무 단어가 없다. 직무 필터가
    버리면 사람 눈에는 데이터 직무가 보이는 공고가 통째로 사라진다.
    """

    def _drive(self, source_id, departments, company="테스트커머스"):
        import dataclasses

        return dataclasses.replace(
            posting(source_id, "2026년 하반기 신입사원 공개채용", "<p>[본문 없음] 이미지</p>", company=company),
            departments=departments,
        )

    def test_drive_without_a_role_is_kept_for_review(self):
        rows = run.analyze([self._drive("1", ("2026년 하반기 신입사원 공개채용 #설명회",))])
        assert [r.posting.source_id for r in rows] == ["1"]
        assert rows[0].role_unconfirmed

    def test_drive_with_stated_roles_is_judged_as_before(self):
        assert run.analyze([self._drive("1", ("영업", "재무"))]) == ()

    def test_regular_postings_are_not_marked(self):
        rows = run.analyze([posting("1", "데이터 분석가", "<p>SQL 경험</p>")])
        assert rows[0].role_unconfirmed is False

    def test_region_still_applies(self):
        import dataclasses

        busan = dataclasses.replace(self._drive("1", ()), location="부산")
        assert run.analyze([busan]) == ()

    def test_kept_drives_are_logged(self, capsys):
        run.analyze([self._drive("1", ())])
        assert "직무 미기재 공채 1건" in capsys.readouterr().out


class TestRepostedDuplicates:
    """다른 사이트 공고를 다시 올리는 소스(REPOSTS)는 원래 소스와 겹치면 뺀다(2026-11-04).

    같은 공고가 두 key 로 들어오면 Notion 에 행이 두 개 생긴다. 빼는 일은 수집이 아니라
    분석 단계에서 한다. 빠진 공고도 수집된 것으로 남아야 '마감'이 아니라 '제외됨'이 된다.
    """

    def test_the_repost_is_dropped_and_logged(self, capsys):
        rows = run.analyze(
            [
                posting("1", "데이터 분석가", "<p>SQL 경험</p>"),
                posting("9", "[테스트커머스] 데이터 분석가", "<p>SQL 경험</p>", source="mirror"),
            ],
            reposting=frozenset({"mirror"}),
        )
        assert [r.posting.key for r in rows] == ["board:1"]
        assert "다른 소스와 겹쳐 제외 1건" in capsys.readouterr().out

    def test_a_repost_found_nowhere_else_stays(self):
        rows = run.analyze(
            [posting("9", "데이터 분석가", "<p>SQL 경험</p>", source="mirror")],
            reposting=frozenset({"mirror"}),
        )
        assert [r.posting.key for r in rows] == ["mirror:9"]

    def test_reposting_modules_are_read_from_the_flag(self):
        from types import SimpleNamespace

        modules = [SimpleNamespace(__name__="collect.local.mirror", REPOSTS=True),
                   SimpleNamespace(__name__="collect.local.board")]
        assert run._reposting(modules) == frozenset({"mirror"})


class TestOrdering:

    def test_more_matched_skills_ranks_higher_than_a_better_ratio(self):
        """요구 1건을 갖춘 100% 공고가 요구 5건 중 3건인 공고를 이기면 안 된다."""
        rows = run.analyze(
            [
                posting("1", "데이터 분석가 A", "<p>SQL 하나만 필요합니다</p>"),
                posting("2", "데이터 분석가 B",
                        "<p>SQL 과 Python 과 Tableau, 그리고 Airflow 와 Spark 경험</p>"),
            ]
        )
        assert rows[0].posting.source_id == "2"
        assert len(rows[0].gap.matched) > len(rows[1].gap.matched)


class TestDedupe:
    def test_same_key_is_kept_once(self):
        """수집기가 목록을 여러 번 받으면 같은 공고가 두 번 온다."""
        duplicated = [posting("1", "데이터 분석가", "<p>SQL</p>", source="board")] * 2
        assert len(run._dedupe(duplicated)) == 1

    def test_same_id_from_different_sources_is_not_a_duplicate(self):
        rows = run._dedupe(
            [
                posting("1", "데이터 분석가", "<p>SQL</p>", source="search"),
                posting("1", "데이터 분석가", "<p>SQL</p>", source="board"),
            ]
        )
        assert len(rows) == 2

    def test_order_is_preserved(self):
        rows = run._dedupe(
            [
                posting("1", "첫째", "<p>SQL</p>"),
                posting("2", "둘째", "<p>SQL</p>"),
                posting("1", "첫째", "<p>SQL</p>"),
            ]
        )
        assert [r.source_id for r in rows] == ["1", "2"]


class TestEmptyInput:
    def test_analyze_of_nothing_is_empty(self):
        assert run.analyze([]) == ()

    def test_postings_with_no_data_role_yield_nothing(self):
        assert run.analyze([posting("1", "영업관리", "<p>영업 경험</p>")]) == ()


class TestFilterLog:
    """어느 규칙이 얼마나 걸렀는지 매 실행 보여야 한다.

    직무 무관은 세 필터 중 가장 크게 거른다(2026-09-17 실측: 214건 중 166건).
    그런데 오래도록 세지도 찍지도 않아서, 로그의 제외 건수를 다 더해도 분석
    대상 수가 안 나왔다. 규칙을 잘못 고쳐 멀쩡한 공고를 걸러내기 시작해도
    로그에는 아무 변화가 없었다.
    """

    def test_off_target_roles_are_counted(self, capsys):
        run.analyze([
            posting("1", "데이터 분석가", "<p>SQL 경험</p>"),
            posting("2", "영업관리", "<p>영업 경험</p>"),
            posting("3", "주방 보조", "<p>조리 경험</p>"),
        ])
        assert "직무가 맞지 않아 제외 2건" in capsys.readouterr().out

    def test_nothing_filtered_says_nothing(self, capsys):
        run.analyze([posting("1", "데이터 분석가", "<p>SQL 경험</p>")])
        assert "제외" not in capsys.readouterr().out

    def test_the_counts_add_up_to_what_is_analyzed(self, capsys):
        """제외 건수를 다 빼면 분석 대상이 나와야 한다. 이게 안 맞으면
        어딘가에서 조용히 빠지는 필터가 있다는 뜻이다."""
        postings = [
            posting("1", "데이터 분석가", "<p>SQL 경험</p>"),
            posting("2", "영업관리", "<p>영업 경험</p>"),
            posting("3", "데이터 분석가", "<p>SQL 경험</p>"),
        ]
        rows = run.analyze(postings)
        out = capsys.readouterr().out
        excluded = sum(int(m) for m in re.findall(r"제외 (\d+)건", out))
        assert len(postings) - excluded == len(rows)


class TestCompleteSources:
    """어느 소스의 '목록에 없음'을 마감으로 믿을 수 있는가.

    틀리면 수집이 실패한 날 멀쩡한 공고가 전부 마감으로 찍힌다.
    """

    #: 보드를 여러 개 가진 완전 소스를 흉내 낸다. 실제 소스 목록이 바뀌어도
    #: 이 클래스가 검사하는 판정 규칙은 그대로여야 한다.
    EXHAUSTIVE = frozenset({"boards", "board"})

    def test_all_boards_fetched_and_non_empty_is_complete(self):
        outcomes = [("boards", True, 370), ("boards", True, 44)]
        assert run._complete_sources(outcomes, self.EXHAUSTIVE) == frozenset({"boards"})

    def test_one_failed_board_makes_the_source_incomplete(self):
        outcomes = [("boards", True, 370), ("boards", False, 0)]
        assert run._complete_sources(outcomes, self.EXHAUSTIVE) == frozenset()

    def test_an_empty_board_is_treated_as_an_outage(self):
        """200 에 빈 목록이 오는 날도 있다. 그걸 '전부 마감'으로 읽으면 안 된다."""
        outcomes = [("boards", True, 370), ("boards", True, 0)]
        assert run._complete_sources(outcomes, self.EXHAUSTIVE) == frozenset()

    def test_search_sources_are_never_complete(self):
        """키워드 검색 + 페이지 상한인 소스는 목록이 전체가 아니다."""
        assert run._complete_sources([("search", True, 500)], self.EXHAUSTIVE) == frozenset()

    def test_sources_are_judged_independently(self):
        outcomes = [("boards", False, 0), ("board", True, 54)]
        assert run._complete_sources(outcomes, self.EXHAUSTIVE) == frozenset({"board"})


class TestRegion:
    """수도권만 남긴다(2026-09-10). 판정 규칙 자체는 test_region.py 에 있다."""

    def test_non_capital_area_posting_is_excluded(self):
        import dataclasses

        busan = dataclasses.replace(
            posting("1", "데이터 분석가", "<p>SQL 경험</p>"), location="부산광역시 해운대구"
        )
        assert run.analyze([busan]) == ()

    def test_region_in_the_title_beats_the_address(self):
        import dataclasses

        hq_address = dataclasses.replace(
            posting("1", "데이터 분석가 (Growth), 부산", "<p>SQL 경험</p>"),
            location="서울특별시 강남구",
        )
        assert run.analyze([hq_address]) == ()

    def test_unknown_region_is_kept(self):
        import dataclasses

        unknown = dataclasses.replace(
            posting("1", "데이터 분석가", "<p>SQL 경험</p>"), location="South Korea"
        )
        assert len(run.analyze([unknown])) == 1


class TestNoticesAreNotContent:
    """수집 표식은 '본문이 없다'는 메타데이터다. 스킬·경험·경력 추출이 이것을
    본문으로 읽으면 표식 문구에 든 단어가 가짜 매칭을 만든다."""

    def _analyze(self, notice_words):
        import dataclasses

        from collect.schema import NOTICE_PREFIX

        body = f"<p>{NOTICE_PREFIX} {notice_words}</p>"
        return run.analyze([dataclasses.replace(posting("1", "데이터 분석가", body))])

    IMAGE_NOTICE = "공고 본문이 이미지라 텍스트가 없습니다"
    SEARCH_NOTICE = "API에는 본문이 없습니다. 아래는 키워드 요약입니다"

    def _plain(self, words):
        return run.analyze([posting("1", "데이터 분석가", f"<p>{words}</p>")])

    def test_notice_words_do_not_become_skills(self):
        """이미지 본문 표식의 '이미지라'가 Jira 로 잡혔다."""
        rows = self._analyze(self.IMAGE_NOTICE)
        assert rows and not rows[0].gap.matched and not rows[0].gap.missing

    def test_notice_words_do_not_become_pitches(self):
        """사람인 표식의 '키워드'·'API'가 텍스트 분석·파이프라인 경험으로 잡혔다."""
        rows = self._analyze(self.SEARCH_NOTICE)
        assert rows and rows[0].experiences == ()

    def test_the_same_words_outside_a_notice_do_match(self):
        """위 두 테스트가 헛돌지 않는다는 증거. 표식 머리말만 빼면 걸린다."""
        assert self._plain(self.IMAGE_NOTICE)[0].gap.missing
        assert self._plain(self.SEARCH_NOTICE)[0].experiences


class TestCompanySizes:
    """규모 조회는 분석이 끝난 공고 중 화이트리스트 밖 회사만 한다.
    수집한 공고 전부(하루 200건 가까이)의 회사를 물으면 소스 서버에 부담이 된다."""

    TODAY = date(2026, 9, 11)
    BODY = "<p>SQL 활용 경험</p>"

    def _rows(self):
        return run.analyze([
            posting("1", "데이터 분석가", self.BODY, company="작은회사", source="board", company_id="C1"),
            posting("2", "데이터 분석가", self.BODY, company="쿠팡", source="board", company_id="C2"),
            posting("3", "데이터 분석가", self.BODY, company="아이디없음", source="board"),
            posting("4", "데이터 분석가", self.BODY, company="검색회사", source="search", company_id="S1"),
        ])

    def _attach(self, tmp_path, answers):
        asked = []

        def fetch(company_id):
            asked.append(company_id)
            return answers.get(company_id)

        rows = run.attach_company_sizes(
            self._rows(), today=self.TODAY, fetchers={"board": fetch}, cache_dir=tmp_path
        )
        return {r.posting.company: r.scale for r in rows}, asked

    def test_only_non_whitelisted_companies_with_an_id_are_asked(self, tmp_path):
        _, asked = self._attach(tmp_path, {})
        assert asked == ["C1"]

    def test_looked_up_size_fills_the_scale(self, tmp_path):
        scales, _ = self._attach(tmp_path, {"C1": CompanyProfile(headcount_max=40, founded_year=2022)})
        assert scales["작은회사"] == "스타트업"
        assert scales["쿠팡"] == "대기업"

    def test_sources_without_company_info_stay_etc(self, tmp_path):
        scales, _ = self._attach(tmp_path, {})
        assert scales["검색회사"] == "기타"
        assert scales["아이디없음"] == "기타"

    def test_order_and_count_are_unchanged(self, tmp_path):
        before = [r.posting.key for r in self._rows()]
        rows = run.attach_company_sizes(
            self._rows(), today=self.TODAY, fetchers={"board": lambda cid: None}, cache_dir=tmp_path
        )
        assert [r.posting.key for r in rows] == before


class TestPersonalConfig:
    """개인 설정은 저장소에 없고 같은 형식의 더미(.example.yaml)만 있다."""

    def test_tests_run_on_the_examples(self):
        assert run._config_path("profile.yaml").name == "profile.example.yaml"

    def test_personal_file_wins_when_present(self, tmp_path, monkeypatch):
        monkeypatch.delenv(run.EXAMPLE_ENV)
        monkeypatch.setattr(run, "CONFIG_DIR", tmp_path)
        (tmp_path / "profile.yaml").write_text("skills: []", encoding="utf-8")
        assert run._config_path("profile.yaml") == tmp_path / "profile.yaml"

    def test_missing_personal_file_falls_back_to_the_example(self, tmp_path, monkeypatch):
        monkeypatch.delenv(run.EXAMPLE_ENV)
        monkeypatch.setattr(run, "CONFIG_DIR", tmp_path)
        assert run._config_path("companies.yaml") == tmp_path / "companies.example.yaml"
        assert run.missing_personal_configs() == run.PERSONAL_CONFIGS

    def test_shared_configs_never_fall_back(self):
        assert run._config_path("skills.yaml").name == "skills.yaml"

    def test_every_personal_config_has_an_example(self):
        for name in run.PERSONAL_CONFIGS:
            assert run._config_path(name).exists(), name


class TestLocalSources:
    """저장소에 넣지 않는 개인용 수집기는 collect/local/ 에 두면 자동으로 붙는다.
    공개 코드에는 그 소스의 이름이 나오지 않는다."""

    def test_missing_folder_means_no_local_sources(self):
        assert run._local_sources("collect.no_such_folder") == []

    def test_flagged_local_sources_count_as_exhaustive(self):
        from types import SimpleNamespace

        board = SimpleNamespace(__name__="collect.local.board", EXHAUSTIVE=True)
        search = SimpleNamespace(__name__="collect.local.search")
        assert run._exhaustive([board, search]) == {"board"}

    def test_complete_sources_uses_the_given_exhaustive_set(self):
        outcomes = [("board", True, 5)]
        assert run._complete_sources(outcomes, frozenset()) == frozenset()
        assert run._complete_sources(outcomes, frozenset({"board"})) == frozenset({"board"})


class TestPublishDashboard:
    """대시보드는 공고 적재가 끝난 뒤의 덤이다. 실패해도 파이프라인을 멈추지 않는다."""

    def test_skipped_without_env(self, monkeypatch, capsys):
        monkeypatch.setattr(run.DashboardSync, "from_env", classmethod(lambda cls: None))
        run.publish_dashboard((), created=0, run_date="2026-09-15")
        assert "건너뜁니다" in capsys.readouterr().err

    def test_failure_is_reported_not_raised(self, monkeypatch, capsys):
        class Broken:
            def sync_skills(self, rows):
                raise OSError("network down")

        monkeypatch.setattr(run.DashboardSync, "from_env", classmethod(lambda cls: Broken()))
        run.publish_dashboard((), created=0, run_date="2026-09-15")
        assert "network down" in capsys.readouterr().err

    def test_skill_rows_use_the_same_owned_rule_as_analyze(self, monkeypatch):
        captured = {}

        class Recorder:
            def sync_skills(self, rows):
                captured["rows"] = rows
                return SkillSyncResult(created=0, updated=0, cleared=0, failed=0, pages={})

            def write_summary(self, summary, run_date):
                captured["summary"] = summary
                return True

        monkeypatch.setattr(run.DashboardSync, "from_env", classmethod(lambda cls: Recorder()))
        run.publish_dashboard((), created=2, run_date="2026-09-15")

        entries, tools, book = run._skill_sources()
        expected_owned = set(tools) | book.proven_skills()
        assert {r.skill_id for r in captured["rows"] if r.owned} == expected_owned
        assert captured["summary"].new_postings == 2

    def test_row_building_failure_is_reported_not_raised(self, monkeypatch, capsys):
        class Working:
            def sync_skills(self, rows):
                return SkillSyncResult(created=0, updated=0, cleared=0, failed=0, pages={})

            def write_summary(self, summary, run_date):
                return True

        monkeypatch.setattr(run.DashboardSync, "from_env", classmethod(lambda cls: Working()))
        monkeypatch.setattr(
            run,
            "build_skill_rows",
            lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("bad row")),
        )
        run.publish_dashboard((), created=0, run_date="2026-09-15")
        assert "bad row" in capsys.readouterr().err

    def test_any_exception_from_sync_is_reported_not_raised(self, monkeypatch, capsys):
        """가드가 넓다: OSError, ValueError, KeyError 가 아닌 예외도 경고만 남긴다."""
        class Broken:
            def sync_skills(self, rows):
                raise TypeError("shape")

        monkeypatch.setattr(run.DashboardSync, "from_env", classmethod(lambda cls: Broken()))
        run.publish_dashboard((), created=0, run_date="2026-09-15")
        assert "shape" in capsys.readouterr().err

    def test_a_failed_summary_write_does_not_skip_the_course_recommendations(self, monkeypatch, capsys):
        """write_summary 가 실패해도 강의 추천은 그대로 이어져야 한다.
        요약과 스킬 DB 갱신을 한 try 로 묶으면, 요약만 죽어도 추천이 통째로 건너뛰어진다."""
        class Broken:
            def sync_skills(self, rows):
                from report.dashboard import SkillSyncResult

                return SkillSyncResult(created=0, updated=0, cleared=0, failed=0, pages={"powerbi": "p1"})

            def write_summary(self, summary, run_date):
                raise OSError("summary write failed")

        monkeypatch.setattr(run.DashboardSync, "from_env", classmethod(lambda cls: Broken()))

        called = {}

        def fake_publish_courses(skills, pages, *, run_date):
            called["pages"] = pages

        monkeypatch.setattr(run, "publish_courses", fake_publish_courses)
        run.publish_dashboard((), created=0, run_date="2026-09-15")

        assert called == {"pages": {"powerbi": "p1"}}
        assert "summary write failed" in capsys.readouterr().err


class TestPublish:
    """publish 가 결과를 대시보드에 그대로 전달하는지."""

    def test_created_count_and_run_date_reach_the_dashboard(self, monkeypatch):
        from report.notion import RetireResult, SyncResult

        class FakeSync:
            def push(self, rows, names, *, featured_skills=()):
                return SyncResult(created=3, updated=0, failed=0)

            def retire(self, *, active, collected, complete_sources, today):
                return RetireResult(excluded=0, closed=0, unchanged=0, skipped=0, failed=0)

        monkeypatch.setattr(run.NotionSync, "from_env", classmethod(lambda cls: FakeSync()))

        recorded = {}

        def fake_publish_dashboard(rows, *, created, run_date):
            recorded["created"] = created
            recorded["run_date"] = run_date

        monkeypatch.setattr(run, "publish_dashboard", fake_publish_dashboard)

        run.publish((), collected=set(), complete_sources=frozenset(), run_date="2026-09-15")

        assert recorded["created"] == 3
        assert recorded["run_date"] == "2026-09-15"


def _training_course(course_id, *, title="Power BI 입문", start="2026-10-01"):
    from collect.training import Course

    return Course(
        course_id=course_id, degree="1", institution_id="I1", title=title,
        institution="어느학원", address="서울 강남구", start=start, end="2026-11-30",
        target="국민내일배움카드(일반)", weekend="3", satisfaction=90.0, capacity=20,
        applicants=3, total_fee=300000, url="https://work24.go.kr/x",
    )


def _fake_config(*, skills, training):
    """publish_courses 가 부르는 두 설정만 대역으로 준다."""
    def config(name):
        if name == "skills.yaml":
            return skills
        if name == "training.yaml":
            return training
        raise AssertionError(f"이 테스트가 예상하지 않은 설정: {name}")

    return config


DEFAULT_TRAINING_CFG = dict(
    window_days=90, min_demand=2, per_skill=5, pages=1,
    list_cache_days=7, detail_cache_days=30,
    metro_prefixes=["서울"], exclude_targets=[], exclude_title_words=[],
)


class TestCollectExperiments:
    """측정용 수집은 본 파이프라인과 섞이지 않는다.

    직군을 넓힐지 정하려면 그 직군 공고를 먼저 모아 봐야 한다. 그런데 본 수집기의
    상한(max_jobs)을 같이 쓰면 상한에 걸린 날 그 소스 전체가 불완전으로 찍혀
    마감 판정이 멈춘다. 그래서 캐시도 스냅샷도 따로 두고, 분석과 Notion 에는
    넣지 않는다.
    """

    def _module(self, *, specs, fail=False):
        from types import SimpleNamespace
        calls = []

        def fetch_payload(spec, cache_path):
            calls.append(cache_path)
            if fail:
                raise OSError("API 가 응답하지 않습니다")
            return {"spec": spec}

        def parse_board(payload, spec, *, fetched_at):
            return SimpleNamespace(postings=[posting(f"m-{spec}", "CRM 마케터", "<p>SQL</p>")])

        module = SimpleNamespace(__name__="collect.local.board", EXPERIMENT_SPECS=specs,
                                 fetch_payload=fetch_payload, parse_board=parse_board)
        return module, calls

    def test_each_spec_gets_its_own_snapshot_and_cache(self, tmp_path, monkeypatch, capsys):
        module, calls = self._module(specs={"marketing": "crm"})
        monkeypatch.setattr(run, "ROOT", tmp_path)
        monkeypatch.setattr(run, "_local_sources", lambda: [module])

        run.collect_experiments("2026-09-18", "2026-09-18T10:00:00+09:00")

        snap = tmp_path / "store" / "snapshots" / "experiments" / "board-marketing-2026-09-18.jsonl"
        assert snap.exists() and len(snap.read_text(encoding="utf-8").splitlines()) == 1
        # 본 수집기 캐시(board-날짜)와 겹치지 않는 이름이어야 한다
        assert calls == [tmp_path / "store" / "raw" / "board-marketing-2026-09-18.json"]
        assert "[측정] board-marketing 1건" in capsys.readouterr().out

    def test_the_main_snapshot_folder_is_not_touched(self, tmp_path, monkeypatch):
        """시장 분석은 store/snapshots/*.jsonl 만 센다. 측정 공고가 섞이면
        README 의 674건 같은 통계가 조용히 바뀐다."""
        module, _ = self._module(specs={"marketing": "crm"})
        monkeypatch.setattr(run, "ROOT", tmp_path)
        monkeypatch.setattr(run, "_local_sources", lambda: [module])
        run.collect_experiments("2026-09-18", "2026-09-18T10:00:00+09:00")
        assert list((tmp_path / "store" / "snapshots").glob("*.jsonl")) == []

    def test_modules_without_experiments_are_skipped(self, tmp_path, monkeypatch, capsys):
        from types import SimpleNamespace
        monkeypatch.setattr(run, "ROOT", tmp_path)
        monkeypatch.setattr(run, "_local_sources",
                            lambda: [SimpleNamespace(__name__="collect.local.plain")])
        run.collect_experiments("2026-09-18", "2026-09-18T10:00:00+09:00")
        assert capsys.readouterr().out == ""

    def test_a_failure_is_reported_not_raised(self, tmp_path, monkeypatch, capsys):
        module, _ = self._module(specs={"marketing": "crm"}, fail=True)
        monkeypatch.setattr(run, "ROOT", tmp_path)
        monkeypatch.setattr(run, "_local_sources", lambda: [module])
        run.collect_experiments("2026-09-18", "2026-09-18T10:00:00+09:00")
        assert "API 가 응답하지 않습니다" in capsys.readouterr().err


class TestTidyRawCache:
    """공고 원본 압축은 뒷정리다. 실패해도 실행을 막지 않는다."""

    def test_yesterdays_raw_files_are_packed(self, tmp_path, monkeypatch, capsys):
        raw = tmp_path / "store" / "raw"
        raw.mkdir(parents=True)
        (raw / "catch-2026-09-16.json").write_text("{}", encoding="utf-8")
        (raw / "catch-2026-09-17.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(run, "ROOT", tmp_path)

        run.tidy_raw_cache("2026-09-17")

        assert (raw / "catch-2026-09-16.json.gz").exists()
        assert (raw / "catch-2026-09-17.json").exists(), "오늘 것은 아직 읽힌다"
        assert "1개" in capsys.readouterr().out

    def test_nothing_to_pack_says_nothing(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "store" / "raw").mkdir(parents=True)
        monkeypatch.setattr(run, "ROOT", tmp_path)
        run.tidy_raw_cache("2026-09-17")
        assert capsys.readouterr().out == ""

    def test_a_failure_is_reported_not_raised(self, monkeypatch, capsys):
        monkeypatch.setattr(
            run, "compress_old",
            lambda *a, **k: (_ for _ in ()).throw(OSError("디스크가 꽉 찼습니다")),
        )
        run.tidy_raw_cache("2026-09-17")
        assert "디스크가 꽉 찼습니다" in capsys.readouterr().err


def _quiet_sync():
    """push 와 retire 를 조용히 받아 주는 대역."""
    class Quiet:
        def push(self, recs, pages, *, featured=()):
            return CourseSyncResult(created=0, updated=0, failed=0)

        def retire(self, keys):
            return 0

    return Quiet()


class TestPublishCourses:
    """훈련 추천은 대시보드의 덤이다. 실패해도 경고만 남긴다."""

    @pytest.fixture(autouse=True)
    def no_sleep(self, monkeypatch):
        """검색어와 본인부담액 사이의 페이싱이 테스트를 느리게 만들지 않게 한다."""
        calls = []
        monkeypatch.setattr(run.time, "sleep", lambda seconds: calls.append(seconds))
        self.sleep_calls = calls

    def test_skipped_without_the_key(self, monkeypatch, capsys):
        monkeypatch.delenv("WORK24_TRAINING_KEY", raising=False)
        run.publish_courses((), {}, run_date="2026-09-16")
        assert "WORK24_TRAINING_KEY" in capsys.readouterr().err

    def test_skipped_without_the_course_database(self, monkeypatch, capsys):
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: None))
        run.publish_courses((), {}, run_date="2026-09-16")
        assert "NOTION_COURSE_DATABASE_ID" in capsys.readouterr().err

    def test_failure_is_reported_not_raised(self, monkeypatch, capsys):
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: object()))
        monkeypatch.setattr(run, "search_courses", lambda *a, **k: (_ for _ in ()).throw(OSError("api down")))
        run.publish_courses((run.SkillRow(skill_id="powerbi", name="Power BI", category="bi", owned=False,
                                          evidence=(), demand=3, companies=("쿠팡",)),),
                            {"powerbi": "p1"}, run_date="2026-09-16")
        assert "api down" in capsys.readouterr().err

    def test_searches_only_for_skills_over_the_threshold(self, monkeypatch, capsys):
        calls = []

        class Recorder:
            def push(self, recs, pages, *, featured=()):
                calls.append(("push", len(list(recs))))
                return CourseSyncResult(created=0, updated=0, failed=0)

            def retire(self, keys):
                calls.append(("retire", len(set(keys))))
                return 0

        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: Recorder()))
        monkeypatch.setattr(run, "search_courses", lambda *a, **k: calls.append(("search", k.get("query", a[1]))) or ())

        rows = [
            run.SkillRow(skill_id="powerbi", name="Power BI", category="bi", owned=False,
                         evidence=(), demand=3, companies=("쿠팡",)),
            run.SkillRow(skill_id="ga4", name="GA4", category="product_analytics", owned=False,
                         evidence=(), demand=1, companies=("쿠팡",)),
        ]
        run.publish_courses(rows, {"powerbi": "p1", "ga4": "p2"}, run_date="2026-09-16")

        searched = [c for c in calls if c[0] == "search"]
        assert searched, "공고 2건 이상인 스킬은 검색해야 한다"
        assert all("GA4" not in str(c[1]) for c in searched)

    def test_a_failing_search_term_still_recommends_the_other_terms_courses(self, monkeypatch, capsys):
        """검색어 하나가 죽어도 나머지 검색어의 과정은 그대로 추천에 남는다."""
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")

        class Recorder:
            def push(self, recs, pages, *, featured=()):
                self.recs = list(recs)
                self.featured = featured
                return CourseSyncResult(created=0, updated=0, failed=0)

            def retire(self, keys):
                return 0

        recorder = Recorder()
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: recorder))
        monkeypatch.setattr(
            run, "_config",
            _fake_config(
                skills={"skills": [{"id": "powerbi", "training": {"direct": ["실패어", "성공어"]}}]},
                training=DEFAULT_TRAINING_CFG,
            ),
        )
        good_course = _training_course("G1")

        def fake_search(auth_key, term, **kwargs):
            if term == "실패어":
                raise OSError("검색 서버 오류")
            return (good_course,)

        monkeypatch.setattr(run, "search_courses", fake_search)
        monkeypatch.setattr(run, "fetch_own_fee", lambda *a, **k: None)

        rows = [run.SkillRow(skill_id="powerbi", name="Power BI", category="bi", owned=False,
                              evidence=(), demand=3, companies=("쿠팡",))]
        run.publish_courses(rows, {"powerbi": "p1"}, run_date="2026-09-16")

        assert [r.course.course_id for r in recorder.recs if r.kind != INFLEARN] == ["G1"]
        # 첫 화면에 세울 것은 적재 때 함께 넘어간다. Notion 표가 상위 N 줄을
        # 못 자르므로 파이프라인이 골라 표시해 둔다.
        assert recorder.featured == frozenset({r.key for r in recorder.recs})
        err = capsys.readouterr().err
        assert "강의 검색 실패 (실패어)" in err and "검색 서버 오류" in err

    def test_every_target_skill_gets_a_search_link_on_the_front_page(self, monkeypatch):
        """인프런 검색 링크는 추천 스킬마다 한 줄, 첫 화면에 둔다. 지난 추천으로 내려가지 않게
        오늘 추천 목록에도 넣는다(2026-11-05)."""
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")

        class Recorder:
            def push(self, recs, pages, *, featured=()):
                self.recs, self.featured = list(recs), featured
                return CourseSyncResult(created=0, updated=0, failed=0)

            def retire(self, keys):
                self.active = set(keys)
                return 0

        recorder = Recorder()
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: recorder))
        monkeypatch.setattr(run, "_config", _fake_config(
            skills={"skills": [{"id": "powerbi", "training": {"direct": ["Power BI"]}}]},
            training=DEFAULT_TRAINING_CFG,
        ))
        monkeypatch.setattr(run, "search_courses", lambda *a, **k: (_training_course("G1"),))
        monkeypatch.setattr(run, "fetch_own_fee", lambda *a, **k: None)

        rows = [run.SkillRow(skill_id="powerbi", name="Power BI", category="bi", owned=False,
                             evidence=(), demand=3, companies=("쿠팡",))]
        run.publish_courses(rows, {"powerbi": "p1"}, run_date="2026-09-16")

        links = [r for r in recorder.recs if r.kind == INFLEARN]
        assert [r.skill_id for r in links] == ["powerbi"]
        assert links[0].key in recorder.featured and links[0].key in recorder.active

    def test_a_failing_own_fee_lookup_still_pushes_the_course_with_none(self, monkeypatch, capsys):
        """본인부담액 조회 하나가 죽어도 그 과정은 own_fee 없이 그대로 올라간다."""
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")

        class Recorder:
            def push(self, recs, pages, *, featured=()):
                self.recs = list(recs)
                self.featured = featured
                return CourseSyncResult(created=0, updated=0, failed=0)

            def retire(self, keys):
                return 0

        recorder = Recorder()
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: recorder))
        monkeypatch.setattr(
            run, "_config",
            _fake_config(
                skills={"skills": [{"id": "powerbi", "training": {"direct": ["Power BI"]}}]},
                training=DEFAULT_TRAINING_CFG,
            ),
        )
        monkeypatch.setattr(run, "search_courses", lambda *a, **k: (_training_course("G1"),))
        monkeypatch.setattr(
            run, "fetch_own_fee",
            lambda *a, **k: (_ for _ in ()).throw(ValueError("본인부담액 파싱 실패")),
        )

        rows = [run.SkillRow(skill_id="powerbi", name="Power BI", category="bi", owned=False,
                              evidence=(), demand=3, companies=("쿠팡",))]
        run.publish_courses(rows, {"powerbi": "p1"}, run_date="2026-09-16")

        funded = [r for r in recorder.recs if r.kind != INFLEARN]
        assert len(funded) == 1
        assert funded[0].course.own_fee is None
        err = capsys.readouterr().err
        assert "본인부담액 조회 실패" in err and "본인부담액 파싱 실패" in err

    def test_retire_is_skipped_when_there_are_no_recommendations(self, monkeypatch, capsys):
        """추천이 0건인 날은 지난 추천을 정리하지 않는다. 강의 목록에는 공고의
        complete_sources 같은, 죽은 소스와 빈 결과를 가를 신호가 없기 때문이다."""
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")

        class Recorder:
            retire_called = False

            def push(self, recs, pages, *, featured=()):
                return CourseSyncResult(created=0, updated=0, failed=0)

            def retire(self, keys):
                Recorder.retire_called = True
                return 0

        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: Recorder()))
        monkeypatch.setattr(run, "search_courses", lambda *a, **k: ())

        rows = [run.SkillRow(skill_id="powerbi", name="Power BI", category="bi", owned=False,
                              evidence=(), demand=3, companies=("쿠팡",))]
        run.publish_courses(rows, {"powerbi": "p1"}, run_date="2026-09-16")

        assert Recorder.retire_called is False
        out, err = capsys.readouterr()
        assert "지난 추천 0" in out
        assert "강의 추천 결과가 없어 지난 추천 정리를 건너뜁니다" in err

    def test_sleeps_between_search_terms_and_between_own_fee_calls(self, monkeypatch):
        """검색어 사이, 본인부담액 조회 사이에 REQUEST_INTERVAL_SEC 만큼 쉰다."""
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")

        class Recorder:
            def push(self, recs, pages, *, featured=()):
                self.recs = list(recs)
                self.featured = featured
                return CourseSyncResult(created=0, updated=0, failed=0)

            def retire(self, keys):
                return 0

        recorder = Recorder()
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: recorder))
        monkeypatch.setattr(
            run, "_config",
            _fake_config(
                skills={"skills": [{"id": "powerbi", "training": {"direct": ["검색어1", "검색어2"]}}]},
                training=DEFAULT_TRAINING_CFG,
            ),
        )

        def fake_search(auth_key, term, **kwargs):
            return (_training_course(f"{term}-C"),)

        monkeypatch.setattr(run, "search_courses", fake_search)
        monkeypatch.setattr(run, "fetch_own_fee", lambda *a, **k: None)

        rows = [run.SkillRow(skill_id="powerbi", name="Power BI", category="bi", owned=False,
                              evidence=(), demand=3, companies=("쿠팡",))]
        run.publish_courses(rows, {"powerbi": "p1"}, run_date="2026-09-16")

        assert len([r for r in recorder.recs if r.kind != INFLEARN]) == 2
        # 검색어 2개 사이 1번, 본인부담액 조회 2건 사이 1번.
        assert self.sleep_calls.count(run.REQUEST_INTERVAL_SEC) >= 2

    def test_stale_cache_files_are_pruned_with_the_longer_window(self, monkeypatch, capsys):
        """목록(7일)과 본인부담액(30일) 캐시가 한 폴더에 섞여 있다.

        이름만으로는 어느 쪽인지 모르므로 긴 창으로 지운다. 짧은 창으로 지우면
        아직 읽힐 본인부담액 캐시가 날아가, 과정 하나마다 호출이 한 번씩 더 는다.
        요청 사이에 1초를 두므로 그만큼 실행이 길어지기도 한다.
        """
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: _quiet_sync()))
        monkeypatch.setattr(
            run, "_config",
            _fake_config(skills={"skills": []}, training=DEFAULT_TRAINING_CFG),
        )

        seen = {}

        def fake_prune(cache_dir, today, *, keep_days):
            seen.update(cache_dir=cache_dir, today=today, keep_days=keep_days)
            return 4

        monkeypatch.setattr(run, "prune_cache", fake_prune)
        run.publish_courses((), {}, run_date="2026-09-16")

        assert seen["keep_days"] == 30
        assert seen["today"] == "2026-09-16"
        assert seen["cache_dir"].name == "work24"
        assert "캐시 정리 4" in capsys.readouterr().out

    def test_a_failed_prune_does_not_hide_the_course_summary(self, monkeypatch, capsys):
        """정리는 뒷정리다. 여기서 터져도 추천 결과는 보고돼야 한다."""
        monkeypatch.setenv("WORK24_TRAINING_KEY", "k")
        monkeypatch.setattr(run.CourseSync, "from_env", classmethod(lambda cls: _quiet_sync()))
        monkeypatch.setattr(
            run, "_config",
            _fake_config(skills={"skills": []}, training=DEFAULT_TRAINING_CFG),
        )
        monkeypatch.setattr(
            run, "prune_cache",
            lambda *a, **k: (_ for _ in ()).throw(OSError("파일이 잠겨 있습니다")),
        )
        run.publish_courses((), {}, run_date="2026-09-16")

        out = capsys.readouterr()
        assert "[강의] 대상 스킬 0" in out.out
        assert "파일이 잠겨 있습니다" in out.err


class TestTargetScan:
    """대상 회사 신입 공고를 직무와 상관없이 따로 훑는 수집기(TARGET_SCAN).

    수집기가 데이터 직무 분류로만 목록을 받으면, 사업 직무만으로 낸 대상 회사
    공채는 처음부터 안 들어온다. 판정을 넓혀도 받아 온 적 없는 공고는 못
    고른다. 대상 회사를 가르는 기준은 판정과 같은 companies.yaml 이어야 한다.
    """

    def _module(self, *, target_scan):
        from types import SimpleNamespace
        seen = {}

        def fetch_payload(spec, cache_path, **kwargs):
            seen.update(kwargs)
            return {"complete": True}

        attrs = {"TARGET_SCAN": True} if target_scan else {}
        module = SimpleNamespace(__name__="collect.local.board", DEFAULT_SPEC="spec",
                                 fetch_payload=fetch_payload, **attrs)
        return module, seen

    def test_scanning_sources_get_the_company_rule(self, tmp_path):
        module, seen = self._module(target_scan=True)
        run._fetch_local(module, tmp_path / "board.json")
        is_target = seen["is_target"]
        assert is_target("쿠팡풀필먼트서비스", "2026 하반기 신입 공채")
        assert not is_target("테스트커머스", "2026 하반기 신입 공채")

    def test_scanning_sources_get_the_unstated_drive_rule(self, tmp_path):
        """직무 미기재 공채 판별은 analyze 와 같은 직무 사전(relevance.yaml)을 쓴다."""
        module, seen = self._module(target_scan=True)
        run._fetch_local(module, tmp_path / "board.json")
        rule = seen["is_unstated_drive"]
        title = "2026년 하반기 신입사원 공개채용"
        assert rule(title, (title + " #설명회",))
        assert not rule(title, ("영업", "재무"))

    def test_other_sources_keep_the_old_call(self, tmp_path):
        module, seen = self._module(target_scan=False)
        run._fetch_local(module, tmp_path / "board.json")
        assert seen == {}


class TestTargetCompanyWithoutTier:
    """tier 를 안 적은 대상 회사는 규모를 소스에서 받아 온다(2026-10-05).

    대상 회사라고 해서 규모를 아는 것은 아니다. 모르면 비워 두고, 화면에는
    소스가 준 사실을 쓴다.
    """

    def _book(self, monkeypatch):
        from extract.companies import CompanyBook

        book = CompanyBook.from_config(
            {"companies": [{"name": "플랫폼회사", "aliases": ["플랫폼회사"]}]}
        )
        monkeypatch.setattr(run.CompanyBook, "from_config", classmethod(lambda cls, config: book))

    def test_scale_falls_back_to_the_source_profile(self, monkeypatch):
        self._book(monkeypatch)
        rows = run.analyze([
            posting("1", "데이터 분석가", "<p>SQL 경험</p>", company="플랫폼회사", company_id="c1")
        ])
        assert rows[0].company is not None, "대상 회사로 인식되어야 한다"
        from extract.company_size import UNKNOWN

        assert rows[0].scale == UNKNOWN, "tier 가 없으면 소스 정보가 채우기 전까지는 모름"

        filled = run.attach_company_sizes(
            rows,
            today=date(2026, 10, 5),
            fetchers={"board": lambda cid: CompanyProfile(size_class=None, headcount_max=120, founded_year=2015)},
            cache_dir=None,
        )
        assert filled[0].scale == "중소"

    def test_a_target_company_is_not_downgraded(self, monkeypatch):
        from analyze.priority import assign_priority

        self._book(monkeypatch)
        rows = run.analyze([
            posting("1", "데이터 분석가",
                    "<h3>자격 요건</h3><ul><li>SQL</li><li>이탈 예측과 리텐션 분석</li></ul>",
                    company="플랫폼회사")
        ])
        assert assign_priority(rows[0]) != "낮음"


class TestCollectSurvivesABadSource:
    """한 소스가 JSON 이 아닌 응답(점검 페이지, 반쯤 쓴 캐시)을 줘도 나머지는 돈다."""

    def _module(self, name, fetch):
        from types import SimpleNamespace

        def parse_board(payload, spec, *, fetched_at):
            return SimpleNamespace(postings=[], skipped=[])

        return SimpleNamespace(
            __name__=f"collect.local.{name}", DEFAULT_SPEC="spec", EXHAUSTIVE=True,
            fetch_payload=fetch, parse_board=parse_board,
        )

    def test_a_value_error_skips_only_that_source(self, monkeypatch, capsys):
        import json

        calls = []

        def broken(spec, cache_path):
            return json.loads("<html>점검 중</html>")

        def healthy(spec, cache_path):
            calls.append("healthy")
            return {"complete": True}

        modules = [self._module("broken", broken), self._module("healthy", healthy)]
        monkeypatch.setattr(run, "_local_sources", lambda: modules)

        postings, complete, _ = run.collect("2026-11-09", "2026-11-09T10:30:00+09:00")

        assert calls == ["healthy"]
        assert postings == ()
        assert "broken" not in complete
        assert "수집 실패" in capsys.readouterr().err


class TestPublishSurvivesAFailedRetire:
    """마감 판정이 실패해도 대시보드와 강의는 갱신한다. 공고 적재는 이미 끝났다."""

    def test_the_dashboard_still_runs(self, monkeypatch, capsys):
        from report.notion import SyncResult

        class FakeSync:
            def push(self, rows, names, *, featured_skills=()):
                return SyncResult(created=1, updated=0, failed=0)

            def retire(self, *, active, collected, complete_sources, today):
                raise OSError("Notion 500")

        monkeypatch.setattr(run.NotionSync, "from_env", classmethod(lambda cls: FakeSync()))
        called = []
        monkeypatch.setattr(run, "publish_dashboard", lambda rows, **kw: called.append(kw))

        run.publish((), collected=set(), complete_sources=frozenset(), run_date="2026-11-09")

        assert called == [{"created": 1, "run_date": "2026-11-09"}]
        assert "Notion 500" in capsys.readouterr().err


class TestExitCode:
    """연결이 끊긴 실행은 실패로 끝나야 다음 기회에 다시 돈다(2026-12-08).

    래퍼는 종료 코드 0 인 실행이 있으면 그날은 더 돌지 않는다. 수집 도중 인터넷이
    끊겨 Notion 에 한 건도 못 올린 실행이 0 으로 끝나 재시도가 없었다.
    """

    def _main(self, monkeypatch, tmp_path, *, disconnected=False, published=True):
        calls = []
        rows = (posting("1", "데이터 분석가", "<p>SQL</p>"),)
        monkeypatch.setattr(run, "ROOT", tmp_path)
        monkeypatch.setattr(run, "missing_personal_configs", lambda: [])
        monkeypatch.setattr(run, "collect", lambda *a: (rows, frozenset(), disconnected))
        monkeypatch.setattr(run, "_local_sources", lambda: [])
        monkeypatch.setattr(run, "analyze", lambda *a, **k: ())
        monkeypatch.setattr(run, "attach_company_sizes", lambda analyzed, **k: analyzed)
        monkeypatch.setattr(run, "publish", lambda *a, **k: calls.append("publish") or published)
        monkeypatch.setattr(run, "collect_experiments", lambda *a: calls.append("experiments"))
        return run.main(), calls

    def test_a_clean_run_succeeds(self, monkeypatch, tmp_path):
        assert self._main(monkeypatch, tmp_path)[0] == 0

    @pytest.mark.parametrize("broken", [{"disconnected": True}, {"published": False}])
    def test_a_broken_run_finishes_every_step_but_fails(self, monkeypatch, tmp_path, broken):
        code, calls = self._main(monkeypatch, tmp_path, **broken)
        assert code == 1
        assert calls == ["publish", "experiments"]

    @pytest.mark.parametrize("error, expected", [
        (urllib.error.URLError("getaddrinfo failed"), True),
        (ConnectionResetError("끊김"), True),
        (TimeoutError("시간 초과"), True),
        (urllib.error.HTTPError("u", 503, "점검", {}, None), False),
        (OSError("HTTP 429"), False),
        (ValueError("JSON 아님"), False),
    ])
    def test_only_a_lost_connection_asks_for_a_retry(self, monkeypatch, error, expected):
        """서버가 거절한 날 다시 돌면 거절한 서버를 또 두드리게 된다."""
        from types import SimpleNamespace

        def fetch(spec, cache_path):
            raise error

        module = SimpleNamespace(__name__="collect.local.board", DEFAULT_SPEC="spec", fetch_payload=fetch)
        monkeypatch.setattr(run, "_local_sources", lambda: [module])
        assert run.collect("2026-12-08", "2026-12-08T13:00:00+09:00")[2] is expected

    @pytest.mark.parametrize("counts, retire_fails, expected", [
        (dict(created=1, updated=2, failed=0), False, True),
        (dict(created=0, updated=0, failed=4), False, False),
        (dict(created=0, updated=3, failed=1), False, True),
        (dict(created=1, updated=2, failed=0), True, False),
    ])
    def test_publish_reports_whether_notion_was_reached(self, monkeypatch, counts, retire_fails, expected):
        """한 행만 계속 거절당하는 날까지 실패로 보면 매번 다시 돈다."""
        from report.notion import RetireResult, SyncResult

        class FakeSync:
            def push(self, rows, names, *, featured_skills=()):
                return SyncResult(**counts)

            def retire(self, **kwargs):
                if retire_fails:
                    raise OSError("getaddrinfo failed")
                return RetireResult(excluded=0, closed=0, unchanged=0, skipped=0, failed=0)

        monkeypatch.setattr(run.NotionSync, "from_env", classmethod(lambda cls: FakeSync()))
        monkeypatch.setattr(run, "publish_dashboard", lambda rows, **kw: None)
        ok = run.publish((), collected=set(), complete_sources=frozenset(), run_date="2026-12-08")
        assert ok is expected
