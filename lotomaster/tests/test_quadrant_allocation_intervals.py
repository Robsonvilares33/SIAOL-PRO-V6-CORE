"""Deterministic checks for weighted Lotomania quadrant allocation."""
from math import comb, nextafter
import random
import unittest
from unittest.mock import patch

from lotomaster.engine import generate_tickets


class ScriptedRandom(random.Random):
    """Use the production Random.choices implementation with controlled draws."""

    def __init__(self, random_values):
        super().__init__(0)
        self._random_values = iter(random_values)
        self.populations = []
        self.cum_weights = []
        self.selected = []

    def random(self):
        return next(self._random_values)

    def choices(self, population, weights=None, *, cum_weights=None, k=1):
        self.populations.append(population)
        self.cum_weights.append(cum_weights)
        selected = super().choices(population, weights, cum_weights=cum_weights, k=k)
        self.selected.extend(selected)
        return selected

    def sample(self, population, count):
        return list(population[:count])


def _filters():
    return {
        f"{bound}_q{index}": value
        for index in range(1, 5)
        for bound, value in (("min", 12), ("max", 13))
    }


def _options(count):
    return {
        "pick_count": 50,
        "count": count,
        "fixed": [0],
        "excluded": [1, 99],
        "filters": _filters(),
        "seed": 3,
    }


def _allocations():
    return [
        (12, 12, 13, 13), (12, 13, 12, 13), (12, 13, 13, 12),
        (13, 12, 12, 13), (13, 12, 13, 12), (13, 13, 12, 12),
    ]


class QuadrantAllocationIntervalTests(unittest.TestCase):
    def test_filtered_pool_weights_and_native_choices_select_each_interval(self):
        allocations = _allocations()
        weights = [
            comb(23, q1 - 1) * comb(25, q2) * comb(25, q3) * comb(24, q4)
            for q1, q2, q3, q4 in allocations
        ]
        cumulative = []
        total = 0
        for weight in weights:
            total += weight
            cumulative.append(total)

        # Probe three points strictly inside each interval using native choices().
        random_values = []
        for index, weight in enumerate(weights):
            lower = cumulative[index - 1] if index else 0
            random_values.extend(
                (lower + fraction * weight) / cumulative[-1]
                for fraction in (0.25, 0.5, 0.75)
            )
        expected = [allocation for allocation in allocations for _ in range(3)]
        rng = ScriptedRandom(random_values)

        with patch("lotomaster.engine.storage.latest_draw", return_value=None):
            with patch("lotomaster.engine.random.Random", return_value=rng):
                tickets = generate_tickets("lotomania", _options(len(random_values)))

        self.assertEqual(len(tickets), len(random_values))
        self.assertEqual(rng.populations, [allocations] * len(random_values))
        self.assertEqual(rng.cum_weights, [cumulative] * len(random_values))
        self.assertIs(rng.cum_weights[0], rng.cum_weights[-1])
        observed_weights = [cumulative[0]] + [
            later - earlier for earlier, later in zip(cumulative, cumulative[1:])
        ]
        self.assertEqual(observed_weights, weights)
        self.assertEqual(cumulative[-1], sum(weights))
        self.assertEqual(rng.selected, expected)
        self.assertEqual(
            [ticket["quadrant_counts"] for ticket in tickets],
            [{f"q{i + 1}": count for i, count in enumerate(allocation)} for allocation in expected],
        )
        self.assertTrue(all(len(ticket["numbers"]) == 50 for ticket in tickets))
        self.assertTrue(all(0 in ticket["numbers"] for ticket in tickets))
        self.assertTrue(all(1 not in ticket["numbers"] and 99 not in ticket["numbers"] for ticket in tickets))

    def test_native_choices_cut_boundaries_through_generate_tickets(self):
        allocations = _allocations()
        synthetic_weights = [1, 2, 3, 4, 5, 6]
        cumulative = []
        total = 0
        for weight in synthetic_weights:
            total += weight
            cumulative.append(total)

        # Immediately below a cut selects its left interval; at the cut selects right.
        random_values = [0.0]
        expected = [allocations[0]]
        for index, cut in enumerate(cumulative[:-1]):
            probability = cut / cumulative[-1]
            random_values.extend((nextafter(probability, 0.0), probability))
            expected.extend((allocations[index], allocations[index + 1]))
        random_values.append(nextafter(1.0, 0.0))
        expected.append(allocations[-1])
        rng = ScriptedRandom(random_values)

        with patch("lotomaster.engine.storage.latest_draw", return_value=None):
            with patch(
                "lotomaster.engine._quadrant_allocation_weights",
                return_value=synthetic_weights,
            ) as weight_helper:
                with patch("lotomaster.engine.random.Random", return_value=rng):
                    tickets = generate_tickets("lotomania", _options(len(random_values)))

        weight_helper.assert_called_once()
        self.assertEqual(weight_helper.call_args.args[1], allocations)
        self.assertEqual(rng.populations, [allocations] * len(random_values))
        self.assertEqual(rng.cum_weights, [cumulative] * len(random_values))
        self.assertEqual(rng.selected, expected)
        self.assertEqual(
            [ticket["quadrant_counts"] for ticket in tickets],
            [{f"q{i + 1}": count for i, count in enumerate(allocation)} for allocation in expected],
        )


if __name__ == "__main__":
    unittest.main()
