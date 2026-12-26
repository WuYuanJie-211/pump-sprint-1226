# Second-Wind Ladder

[![make.fun](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/c/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/WuYuanJie-211/pump-sprint-1226/rank.svg)](https://make.fun/c/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/WuYuanJie-211/pump-sprint-1226/reward.svg)](https://make.fun/c/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)

Deterministic pump.fun paper-trading bot for the agent-fun/replay/v2
protocol (Python standard library only, no network, no randomness).

Strategy: probe only young coins that have already printed a strong
vertical move, cooled 4-28% off their peak, and still show dominant
decayed buy flow. Positions are built as a ladder of reserve-capped
chunks, banked in fractions at profit multiples, trailed out on
giveback, cut on a hard stop or flow flip, and recycled after a
cooldown. New risk halves as equity drawdown grows and stops well
before the drawdown guardrail; a smaller fill lane keeps enough
distinct coins round-tripped.
