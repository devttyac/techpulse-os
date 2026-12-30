# TechPulse OS — Episode 148 Reading Notes

**Date:** `2026-12-29`  
**Title:** Agentic Tool Budgets, Zero-Trust SPIFFE Mesh & eBPF Latency  
**Audio:** `04:32` · Marcus (`Puck`) & Elena (`Kore`) · `mp3 24kHz mono 128kbps libmp3lame` (`0.85s` trailing pause)  
**Notice:** Synthetic sample bundle using RFC-reserved `*.example.org` URLs. Contains zero real third-party content, secrets, or auth state.

---

## 1. AI & Agents — `00:00`

### Bounded Tool-Calling Budgets for Autonomous Coding Agents
- **Domain:** `ai` (`AI & Agents`)
- **Source:** https://ai-systems.example.org/bounded-tool-budgets
- **Takeaways:**
  - Enforcing deterministic per-turn tool budgets and explicit schema-checked handoffs prevents runaway agent loops.
  - Hard call ceilings paired with structured rejection errors cut median token spend by 41% across multi-repository refactoring workloads.
  - Agents stop cleanly on budget exhaustion instead of issuing speculative retries.
- **Interview Angle:** How do you bound autonomous tool execution without degrading multi-step task completion rates?

## 2. Cloud & Platforms — `00:34`

### Cell-Based Control Planes for Multi-Region Kubernetes Upgrades
- **Domain:** `cloud` (`Cloud & Platforms`)
- **Source:** https://cloud-eng.example.org/cell-based-control-planes
- **Takeaways:**
  - Regional cells isolate etcd quorums and API server pools to roughly 20% of tenant capacity per blast zone.
  - Staged upgrade waves soak for 24 hours before promoting to subsequent cells.
  - Automated rollbacks remain deterministic because cell state stays decoupled.
- **Interview Angle:** What tradeoffs separate cell-based Kubernetes control planes from one shared regional cluster?

## 3. Data & Lakehouse — `01:08`

### Iceberg Catalog Compaction Without Streaming Write Stalls
- **Domain:** `data` (`Data & Lakehouse`)
- **Source:** https://data-infra.example.org/iceberg-catalog-compaction
- **Takeaways:**
  - Background compaction queues merge small Parquet files out of band at low I/O priority.
  - Catalog pointers swap atomically using optimistic concurrency control.
  - Conflicts retry only the affected partition manifest instead of stalling live writers.
- **Interview Angle:** How do optimistic manifest retries prevent compaction starvation under continuous ingestion?

## 4. Zero Trust — `01:42`

### Zero-Trust Workload Identity with 30-Minute SPIFFE SVID Rotation
- **Domain:** `sec` (`Zero Trust`)
- **Source:** https://security-eng.example.org/spiffe-svid-rotation
- **Takeaways:**
  - Short-lived X.509 SPIFFE SVIDs rotate automatically every 30 minutes over mTLS via local workload APIs.
  - Static bearer tokens disappear from container environment variables.
  - Compromised host credentials expire rapidly, capping lateral-movement dwell time.
- **Interview Angle:** What operational failure modes must you engineer for when shrinking workload cert TTLs to 30 minutes?

## 5. SRE & eBPF — `02:16`

### eBPF Tail-Latency Profiling Under Production Burst Loads
- **Domain:** `devops` (`SRE & eBPF`)
- **Source:** https://sre-notes.example.org/ebpf-tail-latency
- **Takeaways:**
  - Kernel-level eBPF histograms isolate lock contention and scheduler queueing during traffic bursts.
  - Tracepoints on socket queues and futex paths run with sub-1% CPU overhead and zero recompilation.
  - Noisy-neighbor throttling becomes visible without adding heap allocations to hot paths.
- **Interview Angle:** When is kernel-level eBPF profiling preferable to application OpenTelemetry spans for p99 debugging?

## 6. Distributed — `02:50`

### Deterministic Merkle Attestation Planes for Regional Consensus
- **Domain:** `arch` (`Distributed`)
- **Source:** https://distributed-sys.example.org/merkle-attestation-planes
- **Takeaways:**
  - Signed Merkle root hashes exchanged each heartbeat detect state divergence in logarithmic round trips.
  - Replicas prove equivalence quickly before quorum failover completes.
  - Recovery transfers only diverging leaf ranges instead of full dataset snapshots.
- **Interview Angle:** How does Merkle attestation complement Raft or Paxos log replication during regional partitions?

## 7. FinOps — `03:24`

### Commitment-Aware Autoscaling for Mixed GPU Inference Pools
- **Domain:** `finops` (`FinOps`)
- **Source:** https://finops-lab.example.org/gpu-autoscaling
- **Takeaways:**
  - Baseline traffic saturates reserved GPU commitments first to maximize prepaid utilization.
  - Burst demand spills to spot GPU pools only after queue depth exceeds 78%.
  - Graceful drain policies reclaim spot capacity promptly once load drops, preserving latency SLOs.
- **Interview Angle:** How do you prevent spot preemption spikes from breaching p95 inference latency commitments?

## 8. AI Governance — `03:58`

### Cryptographic Audit Trails for Regulated AI Decision Pipelines
- **Domain:** `gov` (`AI Governance`)
- **Source:** https://ai-gov.example.org/cryptographic-audit-trails
- **Takeaways:**
  - Append-only hash-chained logs bind model version digests, policy bundle hashes, and reviewer approvals.
  - Independent auditors verify provenance integrity offline without querying live inference systems.
  - Human overrides remain explicitly linked to the automated output they superseded.
- **Interview Angle:** What minimum metadata must an immutable AI decision log retain to satisfy post-incident regulatory review?
