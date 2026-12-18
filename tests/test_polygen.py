import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ariobot.bot import _generate_polygen_reply


ROOT = Path(__file__).resolve().parents[1]
POLYGEN = ROOT / "polygen" / "polygen"
GRAMMAR = ROOT / "polygen" / "ario.grm"
CAMUSSO_GRAMMAR = ROOT / "polygen" / "camusso.grm"
ALBERT_COREY_GRAMMAR = ROOT / "polygen" / "albertcorey.grm"


class PolygenGrammarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            result = subprocess.run(
                [str(POLYGEN)], capture_output=True, text=True, timeout=5
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise unittest.SkipTest(f"PolyGen non eseguibile: {error}") from error

        if "usage: polygen" not in result.stdout + result.stderr:
            raise unittest.SkipTest("PolyGen non disponibile su questa piattaforma")

    def run_polygen(self, *options, grammar=GRAMMAR):
        with tempfile.TemporaryDirectory() as directory:
            grammar_copy = Path(directory) / grammar.name
            shutil.copy2(grammar, grammar_copy)
            return subprocess.run(
                [str(POLYGEN), *options, str(grammar_copy)],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )

    def test_grammar_passes_polygen_checker(self):
        result = self.run_polygen("-t")

        self.assertEqual(result.returncode, 0)

    def test_info_describes_the_grammar(self):
        result = self.run_polygen("-info")

        self.assertIn("Il mondo secondo Ario", result.stdout)
        self.assertIn("language: italian", result.stdout)

    def test_generation_is_nonempty_and_varied(self):
        outputs = {
            self.run_polygen("-seed", str(seed)).stdout.strip()
            for seed in range(1, 13)
        }

        self.assertTrue(all(outputs))
        self.assertGreaterEqual(len(outputs), 3)

    def test_default_start_symbol_generates_phrases_and_unindented_speeches(self):
        outputs = [
            self.run_polygen("-seed", str(seed)).stdout.strip()
            for seed in range(1, 25)
        ]
        speeches = [output.splitlines() for output in outputs if len(output.splitlines()) > 1]
        phrases = [output for output in outputs if len(output.splitlines()) == 1]

        self.assertTrue(phrases)
        self.assertTrue(speeches)
        for speech in speeches:
            self.assertEqual(len(speech), 6)
            self.assertTrue(all(line and line == line.lstrip() for line in speech))

    def test_short_phrase_start_symbol_generates_text(self):
        result = self.run_polygen("-S", "Frase", "-seed", "7")

        self.assertTrue(result.stdout.strip())

    def test_bot_reply_generator_uses_the_ario_grammar(self):
        response = _generate_polygen_reply()

        self.assertTrue(response)

    def test_bot_reply_generator_uses_the_camusso_grammar(self):
        response = _generate_polygen_reply(CAMUSSO_GRAMMAR)

        self.assertTrue(response)

    def test_bot_reply_generator_uses_the_grammar_start_symbol(self):
        completed = subprocess.CompletedProcess([], 0, stdout="Risposta generata.", stderr="")
        with patch("ariobot.bot.subprocess.run", return_value=completed) as run:
            response = _generate_polygen_reply()

        command = run.call_args.args[0]
        self.assertNotIn("-S", command)
        self.assertEqual(response, "Risposta generata.")

    def test_albert_corey_grammar_passes_polygen_checker(self):
        result = self.run_polygen("-t", grammar=ALBERT_COREY_GRAMMAR)

        self.assertEqual(result.returncode, 0)

    def test_albert_corey_info_describes_the_grammar(self):
        result = self.run_polygen("-info", grammar=ALBERT_COREY_GRAMMAR)

        self.assertIn("Albert Corey", result.stdout)
        self.assertIn("language: italian", result.stdout)

    def test_albert_corey_generates_varied_stories_with_ordered_milestones(self):
        outputs = {
            self.run_polygen("-seed", str(seed), grammar=ALBERT_COREY_GRAMMAR).stdout.strip()
            for seed in range(1, 13)
        }

        self.assertTrue(all(outputs))
        self.assertGreaterEqual(len(outputs), 3)

        story = next(iter(outputs))
        milestones = (
            "Parigi, 1903",
            "Stati Uniti",
            "macelleria industriale",
            "Saint Louis",
            "2° miglio",
            "4° miglio",
            "7° miglio",
            "Ultimo miglio",
            "Albert arriva secondo",
        )
        positions = [story.index(milestone) for milestone in milestones]
        self.assertEqual(positions, sorted(positions))


if __name__ == "__main__":
    unittest.main()