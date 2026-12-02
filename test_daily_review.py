import json
import os
from collections import Counter
from uuid import uuid4
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from threading import Event, Lock, current_thread
from unittest.mock import MagicMock, Mock, patch

import requests
from run_daily import (HERE, RetryableReviewError, load_llm_settings, main, request_review,
                       retry_after_seconds, retry_delay, review_step, run_reviews, waiting)
from notifications import deliver_pending
from regulation_search import RegulationSearch, words
from fab_batch import read_config
from result_store import ReviewStore, relation


class DailyReviewTest(unittest.TestCase):
    def test_author_message_endings_and_verbatim_quote(self):
        quote = "작업 전에 확인할 것."
        evidence = [{"ref": "E1", "text": quote, "id": "x", "source": "rule", "page": 1}]
        def review(message):
            item = {"step": 1, "kind": "확인 요청", "ref": "E1", "quote": quote, "message": message}
            with patch("run_daily.request_review", return_value={"status": "complete", "findings": [item]}):
                return review_step({}, "prompt", "{}", [{}], 1, evidence)[0]

        for message in ("0.1 kPa의 적용 범위를 명시해 주세요.", "기준이 필요합니다. 절차를 확인하십시오.",
                        "Rev. 2에 적용됩니다."):
            with self.subTest(message=message):
                finding = review(message)
                self.assertEqual((finding[2], finding[-1]), (message, quote))
        for message in ("작업 전에 확인한다.", "보완 필요함", "확인이 필요하다. 기준을 명시해 주세요.",
                        "확인 필요함\n대상을 명시해 주세요.", "문제가 아니다. 확인해 주세요.", "대상이다.확인해 주세요."):
            with self.subTest(message=message), self.assertRaises(RetryableReviewError):
                review(message)

    def test_existing_config_without_example_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "review_prompt.txt").write_bytes((HERE / "review_prompt.txt").read_bytes())
            path = folder / "config.ini"
            cfg = read_config(HERE / "config.example.ini")
            guide = cfg["review"]["guide_source"]
            defaults = [name.strip() for name in cfg["review"]["other_area_sheets"].split(",")]
            docs = {("A", "1"): [{"SOP제목": "연습", "주작업순번": "1", "주작업명": "준비",
                                 "하위작업순번": "1", "하위작업내용": "작업 준비"}]}
            for source, option, expected in ((guide, None, defaults), ("custom.xlsx", None, []),
                                              (guide, "", []), (guide, "X, Y", ["X", "Y"])):
                with self.subTest(source=source, option=option):
                    cfg["review"]["guide_source"] = source
                    cfg.remove_option("review", "other_area_sheets")
                    if option is not None:
                        cfg["review"]["other_area_sheets"] = option
                    with path.open("w", encoding="utf-8") as stream:
                        cfg.write(stream)
                    store = Mock()
                    store.is_current.return_value = False
                    store.load_steps.return_value = {}
                    store.save_step.side_effect = lambda sop, key, step, result: result
                    store.save.return_value = "검토 완료"
                    with (patch("run_daily.HERE", folder), patch("run_daily.RegulationSearch") as search,
                          patch("run_daily.request_review", return_value={"status":"complete","findings":[]}),
                          redirect_stdout(StringIO())):
                        search.return_value.index_hash = "fixture"
                        search.return_value.evidence.return_value = [{"id":"x","source":"test","ref":"E1"}]
                        counts = dict.fromkeys(("검토 완료","재사용","검토 미완료"), 0)
                        run_reviews(docs, store, read_config(path), folder, counts)
                        self.assertEqual(counts["검토 완료"], 1)
                        self.assertEqual(search.call_args.args[-1], expected)

    def test_guide_and_rules_compete_by_step_without_unconditional_guide_rows(self):
        guide = {"domain": "safety_training", "document_type": "guide", "reference_only": False,
                 "source_status": "active", "registry_hash_status": "verified", "structured_record": True,
                 "source": "fixture", "text": "자료 시트: FAB\n"}
        def item(key, term, rule=False):
            return dict(guide, id=key, text=guide["text"] + term,
                        source="rules" if rule else "fixture", document_type="rule" if rule else "guide")
        def step(term):
            return {"SOP제목": "", "주작업명": "", "하위작업내용": term}
        records = [item("other-guide", "gamma"), item("matched-guide", "alpha"),
                   dict(item("matched-rule", "beta", rule=True),
                        source_locator="office_resource_a12::xl/worksheets/sheet1.xml#row=2",
                        applies_to_work_scopes=["scope-X"], applies_to_sites=["site-Z"])]
        records.append(dict(item("different-sheet", "beta"), text="자료 시트: OTHER\nbeta"))
        records.append(dict(item("shared-appendix", "delta"), text="자료 시트: APPENDIX\ndelta"))
        records.extend(item(str(i), "alpha", rule=True) for i in range(32))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.jsonl"
            path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
            search = RegulationSearch(path, "fixture", "FAB", 2, ["OTHER"])
            self.addCleanup(search.db.close)
            self.assertEqual(len(search.evidence(step("alpha"))), 2)
            self.assertEqual(search.evidence(step("alpha"))[0]["id"], "matched-guide")
            self.assertEqual([r["id"] for r in search.evidence(step("beta"))], ["matched-rule"])
            appendix = search.evidence(step("beta"))[0]
            self.assertEqual((appendix["origin"], appendix["document_type"], appendix["applies_to_work_scopes"],
                              appendix["applies_to_sites"]), ("첨부 자료", "rule", ["scope-X"], ["site-Z"]))
            main = search.evidence(step("gamma"))[0]
            self.assertNotIn("origin", main)
            self.assertNotIn("applies_to_work_scopes", main)
            self.assertEqual([r["id"] for r in search.evidence(step("delta"))], ["shared-appendix"])
            mixed = dict(step("1. beta 2) beta"), SOP제목="gamma")
            self.assertEqual(search.evidence(mixed)[0]["id"], "matched-rule")
            self.assertEqual(search.evidence(step("absent")), [])
            default_search = RegulationSearch(path, "fixture", "FAB")
            self.addCleanup(default_search.db.close)
            self.assertEqual(len(default_search.evidence(step("alpha"))), 20)

    def test_numbering_does_not_compete_with_measurements(self):
        self.assertEqual(list(words("1. ０.１kPa 2) 1/2인치 N2")), list(words("0.1 kPa 1/2 인치 N2")))
        self.assertNotEqual(list(words("0.1")), list(words("0 1")))
        self.assertNotEqual(list(words("1/2")), list(words("1.2")))

    def test_trace_preserves_rank_and_all_citations_on_first_record(self):
        db = MagicMock()
        cur = db.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [None, ("2026-11-26",)]
        store = ReviewStore(db, {"result_history_table": "fixture"})
        row = dict(zip(("SOP제목","주작업순번","주작업명","하위작업순번","하위작업내용"),
                       ("title","1","work","1","body")))
        def candidate(rank, key):
            return {"rank": rank, "id": key, "source": "fixture", "page": None}
        candidates = {1: [candidate(1,"a"), candidate(2,"b"), candidate(3,"c")], 2: [candidate(1,"b")]}
        findings = [(1,"확인 요청","확인해 주세요.",key,"fixture",None,"quote") for key in ("c","a")]
        store.save("A","1","digest",[row, dict(row, 하위작업순번="2")],findings,"idx","prompt","model",
                   "workkey",candidates)
        _, records = cur.executemany.call_args.args
        self.assertEqual([(c["id"], c["rank"], c["cited"]) for c in json.loads(records[0][-1])],
                         [("a",1,True), ("b",2,False), ("c",3,True)])
        self.assertIsNone(records[1][-1])
        self.assertEqual(json.loads(records[2][-1]), [dict(candidates[2][0], cited=False)])

    def test_waiting_reports_until_stage_ends(self):
        reported = Event()
        with patch("builtins.print", side_effect=lambda line, **kw: reported.set() if "경과" in line else None) as log:
            with waiting("시험 단계", interval=0.01):
                self.assertTrue(reported.wait(2))
            self.assertTrue(all(call.kwargs["flush"] for call in log.call_args_list))

    def test_batch_progress_counts_saved_reused_and_held(self):
        rows = [{"SOP제목": "연습", "주작업명": "준비", "주작업순번": "1",
                 "하위작업순번": "1", "하위작업내용": "준비 항목 확인"}]
        docs = {(key, "1"): rows for key in ("A", "B", "C")}
        cfg = read_config(HERE / "config.example.ini")
        cfg["llm"]["model_name"] = "fixture"
        output = StringIO()
        with (patch.object(sys, "argv", ["run_daily"]), patch("run_daily.read_config", return_value=cfg),
              patch("run_daily.load_fab_sops", return_value=docs), patch("run_daily.load_sql_adapter"),
              patch("run_daily.ReviewStore") as store, patch("run_daily.RegulationSearch") as search,
              patch("run_daily.request_review", return_value={"status": "complete", "findings": []}) as api,
              redirect_stdout(output), redirect_stderr(output)):
            store.return_value.is_current.side_effect = [False, True, False]
            store.return_value.load_steps.side_effect = lambda *args: {}
            search.return_value.index_hash = "idx"
            store.return_value.save_step.side_effect = lambda sop, key, step, findings: findings
            store.return_value.save.return_value = "검토 완료"
            search.return_value.evidence.side_effect = [[{"ref": "E1", "text": "근거", "id": "x",
                                                         "source": "fixture"}], [{"text": "x" * 160000}]]
            self.assertEqual(main(), 1)
            api.assert_called_once()
        lines = output.getvalue()
        self.assertIn("[1/3] SOP A | AI 응답 대기", lines)
        self.assertIn("[2/3] SOP B | 재사용", lines)
        self.assertIn("[3/3] SOP C | 검토 미완료", lines)
        self.assertIn("설정 160,000자", lines)
        self.assertIn("전체 3건 | 검토 완료 1건 | 재사용 1건 | 검토 미완료 1건", lines)

    def test_parallel_pool_spans_sops_and_only_failed_target_is_retried(self):
        docs = {(sop, "1"): [
            {"SOP제목": sop, "주작업명": "work", "주작업순번": "1",
             "하위작업순번": str(i), "하위작업내용": f"{sop}-{i}"} for i in range(1, 31)
        ] for sop in ("A", "B")}
        cfg = read_config(HERE / "config.example.ini")
        cfg["llm"]["model_name"] = "fixture"
        store = Mock()
        checkpoints = {}
        completed = set()
        def save_step(sop, key, step, findings):
            checkpoints.setdefault((sop, key), {})[step] = findings
            return findings
        def save(sop, *args):
            completed.add(sop)
            return "검토 완료"
        store.save.side_effect = save
        store.is_current.side_effect = lambda sop, *args: sop in completed
        store.load_steps.side_effect = lambda sop, key: dict(checkpoints.get((sop, key), {}))
        store.save_step.side_effect = save_step
        search = Mock(index_hash="idx")
        search.evidence.side_effect = lambda row: [{"ref": "E1", "text": row["하위작업내용"],
                                                    "id": "1", "source": "fixture", "page": 1}]
        hits = []
        active = peak = 0
        lock, full = Lock(), Event()
        def respond(cfg, prompt, payload):
            nonlocal active, peak
            body = json.loads(payload)
            step, rows = body["target_step"], body["rows"]
            sop = rows[0]["SOP제목"]
            self.assertEqual(len(rows), 30)
            self.assertEqual(body["evidence"][0]["text"], rows[step-1]["하위작업내용"])
            with lock:
                active += 1
                peak = max(peak, active)
                hits.append((sop, step))
                if active == 50:
                    full.set()
            try:
                self.assertTrue(full.wait(10))
                if (sop, step) == ("B", 30) and hits.count(("B", 30)) == 1:
                    return {"status": "held", "findings": [], "reason": "근거 적용 조건 확인 필요"}
                return {"status": "complete", "findings": []}
            finally:
                with lock:
                    active -= 1
        def run():
            counts = dict.fromkeys(("검토 완료", "검토 미완료", "재사용"), 0)
            run_reviews(docs, store, cfg, HERE, counts)
            return counts
        with (patch("run_daily.RegulationSearch", return_value=search),
              patch("run_daily.request_review", side_effect=respond),
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            self.assertEqual(run(), {"검토 완료": 1, "검토 미완료": 1, "재사용": 0})
            self.assertEqual(completed, {"A"})
            self.assertEqual(len(hits), 60)
            self.assertEqual(peak, 50)
            self.assertEqual(run(), {"검토 완료": 1, "검토 미완료": 0, "재사용": 1})
            self.assertEqual(hits[60:], [("B", 30)])
            traces = store.save.call_args.args[-1]
            self.assertEqual(len(traces), 30)
            self.assertEqual(traces[1], [{"rank": 1, "id": "1", "source": "fixture", "page": 1}])
            cfg["review"]["max_concurrent_requests"] = "51"
            with self.assertRaises(ValueError):
                run()

    def test_retry_pool_saturates_alongside_new_work_and_recovers_in_one_run(self):
        docs = {(sop, "1"): [
            {"SOP제목": sop, "주작업명": "work", "주작업순번": "1", "하위작업순번": str(i),
             "하위작업내용": f"row {i}"} for i in range(1, size + 1)
        ] for sop, size in (("retry-doc", 41), ("normal-doc", 50))}
        cfg = read_config(HERE / "config.example.ini")
        cfg["llm"].update({"model_name": "fixture", "base_url": "https://fixture.invalid"})
        store = Mock()
        store.is_current.return_value = False
        store.load_steps.side_effect = lambda *args: {}
        store.save_step.side_effect = lambda sop, key, step, result: result
        store.save.return_value = "검토 완료"
        search = Mock(index_hash="idx")
        search.evidence.return_value = [{"ref":"E1", "id":"1", "source":"fixture", "text":"ground", "page":1}]
        self.assertEqual(cfg["review"].getint("max_retry_workers"), 40)
        cfg.remove_option("review", "max_retry_workers")  # Exercise the default in older installations.
        in_flight = set()
        lock, saturated = Lock(), Event()
        active, calls, saves = Counter(), Counter(), Counter()
        def respond(url, **kwargs):
            body = json.loads(kwargs["json"]["messages"][1]["content"])
            sop, step = body["rows"][0]["SOP제목"], body["target_step"]
            lane = current_thread().name.split("_")[0]
            with lock:
                self.assertNotIn((sop, step), in_flight)
                in_flight.add((sop, step))
                calls[sop, step] += 1
                attempt = calls[sop, step]
                active[lane] += 1
                self.assertLessEqual(active["first"], 50)
                self.assertLessEqual(active["retry"], 40)
                if active["first"] == 50 and active["retry"] == 40:
                    saturated.set()
            try:
                if sop == "retry-doc" and attempt == 1:
                    raise requests.ReadTimeout("fixture timeout")
                self.assertTrue(saturated.wait(10))
                findings = []
                if sop == "retry-doc" and step == 1 and attempt <= 5:
                    findings = [{"step":2 if attempt == 2 else 1, "ref":"E1", "kind":"확인 요청",
                                 "quote":"incorrect" if attempt == 3 else "ground",
                                 "message":"확인이 필요하다. 확인해 주세요." if attempt == 4 else "확인해 주세요."}]
                response = Mock(status_code=200)
                response.json.return_value = {"choices":[{"message":{"content":
                    json.dumps({"status":"complete", "findings":findings})}}]}
                return response
            finally:
                with lock:
                    active[lane] -= 1
                    in_flight.remove((sop, step))
        with (patch("run_daily.RegulationSearch", return_value=search),
              patch("run_daily.requests.post", side_effect=respond), patch("run_daily.retry_delay", return_value=0),
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            counts = dict.fromkeys(("검토 완료", "검토 미완료", "재사용"), 0)
            run_reviews(docs, store, cfg, HERE, counts)
        self.assertTrue(saturated.is_set())
        self.assertEqual(counts["검토 완료"], 2)
        self.assertEqual(calls["retry-doc", 1], 5)
        for call in store.save_step.call_args_list:
            sop, _, step, result = call.args
            if sop == "retry-doc" and step == 1:
                self.assertEqual(result["findings"][0][2], "확인해 주세요.")
            saves[sop, step] += 1
        self.assertEqual(len(saves), 91)
        self.assertEqual(saves, dict.fromkeys(calls, 1))
        self.assertTrue(all(calls["normal-doc", i] == 1 for i in range(1,51)))

    def test_transient_errors_and_retry_after(self):
        cfg = read_config(HERE / "config.example.ini")
        cfg["llm"].update({"model_name":"fixture", "base_url":"https://fixture.invalid"})
        for status in (408, 429, 503):
            with self.subTest(status=status), patch("run_daily.requests.post",
                    return_value=Mock(status_code=status, headers={"Retry-After":"37"})):
                with self.assertRaises(RetryableReviewError) as retry:
                    request_review(cfg, "prompt", "{}")
                self.assertEqual(retry.exception.retry_after, 37)
        for status in (400, 401, 403):
            with patch("run_daily.requests.post", return_value=Mock(status_code=status)):
                with self.assertRaises(ValueError) as error:
                    request_review(cfg, "prompt", "{}")
                self.assertNotIsInstance(error.exception, RetryableReviewError)
        with patch("run_daily.time", return_value=0):
            self.assertEqual(retry_after_seconds("Thu, 01 Jan 1970 00:00:13 GMT"), 13)
        self.assertEqual(retry_after_seconds("invalid"), 0)
        self.assertGreaterEqual(retry_delay(10, 350), 350)
        self.assertLessEqual(retry_delay(10000, 0), 300)

    def test_inline_and_external_llm_settings(self):
        cfg = read_config(HERE / "config.example.ini")
        cfg["llm"].update({"base_url": "https://inline.invalid/v1", "model_name": "local",
                           "x_dep_ticket": "fixture-ticket", "max_tokens": "1024"})
        reply = Mock(status_code=200)
        reply.json.return_value = {"choices": [{"message": {"content": "{}"}}]}
        with tempfile.TemporaryDirectory() as tmp, patch("run_daily.requests.post", return_value=reply) as post:
            folder = Path(tmp)
            request_review(load_llm_settings(cfg, folder), "prompt", "rows")
            args, options = post.call_args
            self.assertEqual(args, ("https://inline.invalid/v1/chat/completions",))
            self.assertEqual(options["headers"]["x-dep-ticket"], "fixture-ticket")
            self.assertEqual(options["json"]["max_tokens"], 1024)
            cfg["review"]["llm_config"] = "other.ini"
            (folder / "other.ini").write_text("[llm]\nbase_url=https://other.invalid/v1\nmodel_name=other\n")
            request_review(load_llm_settings(cfg, folder), "prompt", "rows")
            args, options = post.call_args
            self.assertEqual(args, ("https://other.invalid/v1/chat/completions",))
            self.assertNotIn("x-dep-ticket", options["headers"])
            self.assertNotIn("max_tokens", options["json"])
            cfg["review"]["llm_config"] = ""
            cfg["llm"]["max_tokens"] = "-1"
            with self.assertRaises(ValueError):
                request_review(load_llm_settings(cfg, folder), "prompt", "rows")
            self.assertEqual(post.call_count, 2)

    def test_result_names(self):
        self.assertEqual(relation("ehs.FAB_reviews"), '"ehs"."fab_reviews"')
        for name in ("a;b", "", "a..b", "a" * 64):
            with self.subTest(name=name), self.assertRaises(ValueError):
                relation(name)

    @unittest.skipUnless(os.getenv("SOP_TEST_PG_DSN"), "set SOP_TEST_PG_DSN to a disposable PostgreSQL DB")
    def test_api_contract_retry_then_reuse_and_changed_version(self):
        calls = []

        def respond(url, **kwargs):
            self.assertEqual(url, "https://fixture.invalid/v1/chat/completions")
            payload = json.loads(kwargs["json"]["messages"][1]["content"])
            calls.append(payload)
            evidence = payload["evidence"][0]
            findings = [{"step": 1, "kind": "보완 요청", "message": "준비 항목을 확인해 주세요.",
                         "ref": evidence["ref"], "quote": "틀린 인용" if len(calls) == 1 else "준비 항목"}]
            if len(calls) == 3:
                findings = []
            response = Mock(status_code=200)
            response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content":
                json.dumps({"status": "held" if len(calls) == 1 else "complete",
                            "reason": "", "findings": findings})}}]}
            return response

        with tempfile.TemporaryDirectory() as tmp, patch("run_daily.requests.post", side_effect=respond):
            folder = Path(tmp)
            import psycopg2
            schema = "fab_test_" + uuid4().hex
            db = psycopg2.connect(os.environ["SOP_TEST_PG_DSN"])
            self.addCleanup(db.close)
            def sql(query, args=()):
                with db, db.cursor() as cursor:
                    cursor.execute(query, args)
                    return cursor.fetchall() if cursor.description else []
            sql(f"CREATE SCHEMA {schema}")
            self.addCleanup(sql, f"DROP SCHEMA {schema} CASCADE")
            sql(f"SET search_path TO {schema}")
            (folder / "sql_adapter.py").write_text(
                "from contextlib import closing\nimport os, psycopg2, pandas as pd\n"
                f"def iqadb1():\n    return psycopg2.connect(os.environ['SOP_TEST_PG_DSN'], "
                f"options='-c search_path={schema}')\n"
                "def execute_SQL(query):\n    with closing(iqadb1()) as c, c.cursor() as cur:\n"
                "        cur.execute(query)\n        return pd.DataFrame(cur.fetchall(), "
                "columns=[d[0] for d in cur.description])\n", encoding="utf-8")
            sql("CREATE TABLE your_fab_sop_view (sopr_no text,sopr_nm text,sopr_main_seq int,"
                "sopr_main_nm text,sopr_sub_seq int,sopr_sub_ctnt text,CRE_DTTM timestamp)")
            sql("INSERT INTO your_fab_sop_view VALUES('001','연습',1,'준비',1,'준비한다','2026-11-26')")
            cfg = (HERE/"config.example.ini").read_text(encoding="utf-8").replace("llm_config =\n", "llm_config = model.ini\n")
            cfg = cfg.replace("result_history_table = ai_fab_sop_review", f"result_history_table = {schema}.custom_review")
            (folder/"config.ini").write_text(cfg, encoding="utf-8")
            (folder/"model.ini").write_text("[llm]\nbase_url=https://fixture.invalid/v1\nmodel_name=fixture\n")
            item = {"domain":"safety_training","document_type":"guide","reference_only":False,
                    "source_status":"active","registry_hash_status":"verified","source":"통합 환경안전 SOP 가이드_2026-08-27.xlsx",
                    "id":"guide:1","structured_record":True,"text":"자료 시트: 환경안전가이드(FAB)\n준비 항목"}
            (folder/"knowledge_index.jsonl").write_text(json.dumps(item), encoding="utf-8")
            def run(code):
                with patch.object(sys, "argv", ["run_daily", "--config", str(folder/"config.ini"),
                                                "--as-of", "2026-11-26"]), redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as err:
                    self.assertEqual(main(), code, err.getvalue())
                return output.getvalue()
            try:
                run(1)
                self.assertEqual(sql("SELECT count(*) FROM custom_review"), [(0,)])
                run(0)
                self.assertIn("재사용", run(0))
                sql("UPDATE your_fab_sop_view SET sopr_sub_ctnt='준비 항목 확인'")
                run(0)
                self.assertEqual(len(calls), 3)
                self.assertEqual(sql("SELECT kind FROM custom_review ORDER BY reviewed_at"), [("보완 요청",), (None,)])
                cfg = read_config(folder/"config.ini")
                store = ReviewStore(db, cfg["daily_review"])
                cfg["mail"].update({"enabled":"true","host":"smtp.invalid","sender":"test@example.invalid",
                                    "recipient":"review@example.invalid"})
                with patch("notifications.smtplib.SMTP") as mail:
                    deliver_pending(store, cfg)
                    deliver_pending(store, cfg)
                    mail.return_value.__enter__.return_value.send_message.assert_called_once()
                self.assertEqual(sql("SELECT mail_state FROM custom_review WHERE mail_state IS NOT NULL"), [("sent",)])
                sql("INSERT INTO your_fab_sop_view SELECT sopr_no,sopr_nm,sopr_main_seq,"
                    "sopr_main_nm,sopr_sub_seq,sopr_sub_ctnt,'2026-11-26 18:00:00' FROM your_fab_sop_view")
                run(0)
                run(0)
                self.assertEqual(len(calls), 4)
                joined = sql("SELECT s.cre_dttm::time::text, r.kind, r.review_id IS NOT NULL "
                             "FROM your_fab_sop_view s LEFT JOIN custom_review_latest r "
                             "USING (sopr_no,cre_dttm,sopr_main_seq,sopr_sub_seq) ORDER BY s.cre_dttm")
                self.assertEqual(joined, [("00:00:00", None, True), ("18:00:00", "보완 요청", True)])
                self.assertFalse(list(folder.glob("*.sqlite3")))
                # Failure on the second insert rolls back the first row and its pending notification.
                rows = calls[-1]["rows"]
                broken = [*rows, dict(rows[0], 주작업순번="bad")]
                with self.assertRaises(psycopg2.DataError):
                    store.save("bad", "1", "hash", broken, [], "idx", "prompt", "model")
                self.assertFalse(sql("SELECT 1 FROM custom_review WHERE sopr_no='bad'"))
            finally:
                sys.modules.pop("sql_adapter", None)
