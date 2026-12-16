Improve task-agnostic continual learning under tight memory and compute constraints. Maximize accuracy across all seen classes while limiting forgetting and preserving the ability to learn new classes. Predict without a task ID.

Develop mechanisms that work across input domains. Avoid domain-specific techniques such as handcrafted image filters, image descriptors and vision-specific preprocessing. Use the benchmark's standard inputs and focus the contribution on continual learning.

Treat scalability as a soft preference. When performance is comparable, favor lower persistent storage, training cost and inference cost. Explain how these costs grow with backbone size, task count and class count. Include CPU and GPU state, replay, model copies and forward passes per prediction. Flag costly growth and suggest ways to reduce it. Keep promising approaches eligible regardless of architecture or memory strategy.
