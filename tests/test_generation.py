"""
tests/test_generation.py — Unit tests for cover letter, Q&A, and outreach generation.
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent.config import Config
from agent.job_discoverer import JobRecord
from agent.cover_letter_writer import CoverLetterWriter
from agent.answer_generator import AnswerGenerator
from agent.outreach_writer import OutreachWriter
from agent.output_assembler import OutputAssembler
from agent.db import _apply_schema
from llm.client import LLMClient


class TestGenerationEngines(unittest.TestCase):

    def setUp(self):
        # Setup in-memory DB
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        _apply_schema(self.conn)

        # Mock config
        self.config = Config(
            candidate={
                "name": "Akshit Dhiman",
                "email": "akshithdh@gmail.com",
                "resume_path": "./AkshitCV.pdf"
            },
            preferences={
                "target_roles": ["Software Engineer"],
                "locations": ["Remote"],
                "remote_only": True
            },
            llm={
                "provider": "ollama",
                "model": "qwen3:4b",
                "cheap_model": "qwen3:4b",
                "max_cost_per_run_usd": 0.0
            },
            output={
                "base_dir": "./output"
            }
        )

        # Mock LLM Client
        self.llm = MagicMock(spec=LLMClient)

        # Dummy candidate profile
        self.profile = {
            "name": "Akshit Dhiman",
            "email": "akshithdh@gmail.com",
            "skills": ["Next.js", "Node.js", "Express.js"],
            "experience": [
                {
                    "company": "PairLane",
                    "title": "Full Stack Engineer",
                    "bullets": ["Built collaborative coding rooms"]
                }
            ]
        }

        # Dummy job record
        self.job = JobRecord(
            job_id=1,
            company_id=1,
            company_name="Sprinto",
            company_summary="Sprinto automates compliance for SaaS companies.",
            quality_score=85.0,
            company_size_score=85.0,
            title="Senior Full-stack Engineer",
            url="https://jobs.lever.co/Sprinto/cc9fc7a2",
            location="Remote",
            remote_flag=True,
            source="lever",
            date_posted="2026-06-09",
            raw_description="We are looking for a Senior Full-stack Engineer with experience in Next.js and Node.js.",
            parsed_skills=["Next.js", "Node.js"],
            parsed_tech_stack=["Next.js", "Node.js"]
        )

    def tearDown(self):
        self.conn.close()

    def test_cover_letter_generation(self):
        self.llm.call.return_value = "Mocked cover letter body text."
        writer = CoverLetterWriter(self.llm)

        with patch("pathlib.Path.read_text", return_value="Template: {{COMPANY_NAME}} {{JOB_TITLE}}"):
            output = writer.generate(self.job, self.profile)

        self.assertEqual(output, "Mocked cover letter body text.")
        self.llm.call.assert_called_once()

    def test_answer_generator_json_parsing(self):
        mock_json_response = json.dumps({
            "q1": "Answer for why Sprinto",
            "q2": "Answer for why fit",
            "q3": "Elevator pitch",
            "q4": "Achievement",
            "q5": "Technical challenge",
            "q8": "Yes willing to work remote"
        })
        self.llm.call.return_value = mock_json_response
        generator = AnswerGenerator(self.llm)

        with patch("pathlib.Path.read_text", return_value="Template"):
            answers = generator.generate(self.job, self.profile)

        self.assertEqual(answers["q1"], "Answer for why Sprinto")
        self.assertEqual(answers["q2"], "Answer for why fit")
        self.assertEqual(answers["q6"], "[CANDIDATE TO FILL]")
        self.assertEqual(answers["q7"], "[CANDIDATE TO FILL]")

    def test_outreach_writer_recruiter_and_founder(self):
        mock_recruiter_resp = json.dumps({
            "linkedin_message": "LinkedIn note under 300 chars",
            "email_subject": "Outreach Subject",
            "email_body": "Outreach Body"
        })
        mock_founder_resp = json.dumps({
            "subject": "Founder Subject",
            "body": "Founder Body"
        })

        self.llm.call_cheap.side_effect = [mock_recruiter_resp, mock_founder_resp]
        writer = OutreachWriter(self.llm)

        with patch("pathlib.Path.read_text", return_value="Template"):
            rec_out = writer.generate_recruiter_outreach(self.job, self.profile)
            fnd_out = writer.generate_founder_outreach(self.job, self.profile)

        self.assertEqual(rec_out["linkedin_message"], "LinkedIn note under 300 chars")
        self.assertEqual(fnd_out["subject"], "Founder Subject")

    def test_output_assembler_writes_files_and_registers_sqlite(self):
        # Insert test records to satisfy foreign keys
        self.conn.execute(
            "INSERT INTO companies (id, name, website, status) VALUES (1, 'Sprinto', 'http://sprinto.com', 'scored')"
        )
        self.conn.execute(
            """
            INSERT INTO jobs (id, company_id, title, url, location, source, raw_description)
            VALUES (1, 1, 'Senior Full-stack Engineer', 'https://jobs.lever.co/Sprinto/cc9fc7a2', 'Remote', 'lever', 'Desc')
            """
        )
        self.conn.execute(
            """
            INSERT INTO run_log (run_id, started_at, status)
            VALUES ('run_test', '2026-06-09T00:00:00Z', 'running')
            """
        )
        self.conn.commit()

        # Temporary folder for output
        with tempfile.TemporaryDirectory() as tmp_dir:
            self.config.output.base_dir = tmp_dir
            assembler = OutputAssembler(self.config, "run_test", self.conn)

            answers = {f"q{i}": f"Ans {i}" for i in range(1, 10)}
            rec_out = {"linkedin_message": "LI", "email_subject": "Subj", "email_body": "Body"}
            fnd_out = {"subject": "FSubj", "body": "FBody"}

            paths = assembler.write_application_package(
                company_name="Sprinto",
                company_summary="Synthesized summary.",
                company_id=1,
                job=self.job,
                cover_letter="Cover letter text goes here.",
                answers=answers,
                recruiter_outreach=rec_out,
                founder_outreach=fnd_out
            )

            # Assert file existence
            self.assertTrue(Path(paths["cover_letter"]).exists())
            self.assertTrue(Path(paths["application_answers"]).exists())
            self.assertTrue(Path(paths["recruiter_outreach"]).exists())
            self.assertTrue(Path(paths["founder_outreach"]).exists())

            # Verify contents of files
            self.assertIn("Cover letter text", Path(paths["cover_letter"]).read_text())

            # Verify SQLite registration
            artifacts = self.conn.execute("SELECT * FROM artifacts").fetchall()
            self.assertEqual(len(artifacts), 4)
            types = [a["artifact_type"] for a in artifacts]
            self.assertIn("cover_letter", types)
            self.assertIn("application_answers", types)


if __name__ == "__main__":
    unittest.main()
