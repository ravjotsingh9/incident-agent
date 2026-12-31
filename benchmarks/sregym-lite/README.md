# Where the agent stands

The benchmark has not run yet. The owner of the repository starts it under **Actions**, with **Benchmark the agent on SREGym Lite**.

## How it is measured

[SREGym](https://github.com/SREGym/SREGym) is a public benchmark for agents that work on incidents. Its Lite set breaks real applications on Kubernetes in 17 ways. For each one, the workflow [benchmark-sregym.yml](../../.github/workflows/benchmark-sregym.yml):

1. Creates a new cluster, deploys the application, and lets SREGym break it.
2. Gives the agent what SREGym gives to every agent: the name of the application, its namespaces, a description, and that something is wrong. The agent sees the cluster through SREGym's own filter, which hides the test equipment.
3. Lets SREGym's judge compare the diagnosis with the known cause. The judge is a separate model call with a checklist of nine questions. 70% is enough to pass. A diagnosis that gives up is graded too.

## What it does not say

- **It measures the diagnosis alone.** The agent reads and does not repair here. The agents on the leaderboard also repair, and are ranked by both.
- **Each problem runs once.** One problem is 6 points, and a model can answer in another way the next time. SREGym advises three runs of each.
- **The judge is the model that the agent uses too.** The two can share a blind spot. The leaderboard can use another judge, so a difference of a few points means little, and this is not an entry on the leaderboard.
- **The agent works without metrics and logs servers.** SREGym offers them, and this agent has only its Kubernetes tools here.
