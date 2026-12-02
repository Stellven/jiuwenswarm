# RSI-M2-OBSERVER

The RSI package maintainer owns the PC observer and its deployment. The Factory owns each scheduler home and ingested report. The Lab owns admission, trials and evidence. The observer records what it read from the Factory. Opportunity selection, qualification and promotion use their existing authority boundaries.

**RSI-M2-IF-OBSERVER@r1** connects Studio's scheduler store to the observer. Studio creates homes beneath its scheduler root and derives run IDs from the absolute home and task ID. The observer reads verified report references from those homes and persists its progress to an RSI-owned volume. It requires no writer callback, Lab connection or change to the Studio frontend.

See the [acceptance criteria](../../specs/rsi-m2-observer/spec.md), [plan](../../specs/rsi-m2-observer/plan.md) and [verification record](../../specs/rsi-m2-observer/tasks.md).
