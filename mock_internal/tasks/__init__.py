"""Mock long-running task source (docs/12 §7): the first internal capability
provider. Tasks complete lazily — `finish_at` is stamped at submit time and the
first status read at/after that moment flips running→succeeded/failed. No
background worker, deterministic under a monkeypatched clock (tests)."""