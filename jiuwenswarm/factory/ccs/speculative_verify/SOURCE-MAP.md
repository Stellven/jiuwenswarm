# Source Map (llama.cpp @ 9048bad)
- common/speculative.cpp / common/speculative.h — draftless ngram/MTP candidate generation & verification.
- ggml/src/ggml-cuda/mmvq.cu & ggml-cuda.cu — get_mmvq_mmid_max_batch crossover for atch=2..8 on GGML_TYPE_IQ2_XS / GGML_TYPE_MXFP4.
- 	ools/server/server-context.cpp — speculative slot decode loop (remember LOG_INFV(verbosity, ...) requires leading int).
