"""Deterministic checks for weighted Lotomania quadrant allocation."""
from math import comb
import unittest
from unittest.mock import patch

from lotomaster.engine import generate_tickets


class QuadrantAllocationIntervalTests(unittest.TestCase):
    def test_filtered_pool_weights_and_cumulative_interval_boundaries(self):
        allocations = [
            (12, 12, 13, 13), (12, 13, 12, 13), (12, 13, 13, 12),
            (13, 12, 12, 13), (13, 12, 13, 12), (13, 13, 12, 12),
        ]
        weights = [
            comb(23, q1 - 1) * comb(25, q2) * comb(25, q3) * comb(24, q4)
            for q1, q2, q3, q4 in allocations
        ]
        cumulative = []
        total = 0
        for weight in weights:
            total += weight
            cumulative.append(total)

        # Probe each half-open interval at its start, midpoint, and last integer.
        draws = []
        lower = 0
        for upper in cumulative:
            draws.extend((lower, (lower + upper) // 2, upper - 1))
            lower = upper
        expected = []
        for draw in draws:
            for index, upper in enumerate(cumulative):
                if draw < upper:
                    expected.append(allocations[index])
                    break

        class FixedRng:
            def __init__(self):
                self.populations = []
                self.cum_weights = []
                self.selected = []

            def choices(self, population, *, cum_weights, k):
                self.populations.append(population)
                self.cum_weights.append(cum_weights)
                draw = draws[len(self.selected)]
                index = next(i for i, upper in enumerate(cum_weights) if draw < upper)
                self.selected.append(population[index])
                return [population[index]]

            def sample(self, population, count):
                return list(population[:count])

        rng = FixedRng()
        filters = {
            "min_q1": 12, "max_q1": 13,
            "min_q2": 12, "max_q2": 13,
            "min_q3": 12, "max_q3": 13,
            "min_q4": 12, "max_q4": 13,
        }
        with patch("lotomaster.engine.storage.latest_draw", return_value=None):
            with patch("lotomaster.engine.random.Random", return_value=rng):
                tickets = generate_tickets("lotomania", {
                    "pick_count": 50, "count": len(draws), "fixed": [0],
                    "excluded": [1, 99], "filters": filters, "seed": 3,
                })

        self.assertEqual(len(tickets), len(draws))
        self.assertEqual(rng.populations, [allocations] * len(draws))
        self.assertEqual(rng.cum_weights, [cumulative] * len(draws))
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


if __name__ == "__main__":
    unittest.main()
