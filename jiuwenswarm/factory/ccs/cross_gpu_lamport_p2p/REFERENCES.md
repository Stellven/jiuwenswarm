# Cross-GPU references

- [µSmith, arXiv:2612.02898, §2](https://arxiv.org/html/2612.02898v1#S2) covers optimization inside kernels and between them. Use the between-kernel discussion of PDL, Lamport-style tile readiness, cross-GPU peer-memory fusion and L2 prefetch to frame separate experiments. The paper's peer-mapped GPU example uses an NVLink-class fabric.
- [CUDA Programmatic Dependent Launch](https://docs.nvidia.com/cuda/cuda-programming-guide/04-special-topics/programmatic-dependent-launch.html) defines local stream launch attributes and dependency synchronization.
- [DGX Spark CUDA porting guidance](https://docs.nvidia.com/dgx/dgx-spark-porting-guide/latest/porting/cuda.html) documents GB10 coherent-memory and GPUDirect RDMA constraints.
- [ConnectX-7 networking for DGX Spark](https://docs.nvidia.com/dgx/dgx-spark/spark-clustering.html) documents the link and stacked-Spark setup.
