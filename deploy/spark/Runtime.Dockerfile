ARG BASE_RUNTIME=ghcr.io/ggml-org/llama.cpp@sha256:695214dcb4d4062014335702caee98836bbf92c5974b78331c70e152176cbf08
FROM ${BASE_RUNTIME}
USER root
# One runtime layout for every Spark builder (lab_build.runtime_dockerfile has the same layers):
# a layer per change rate, so an unchanged library is a byte-identical layer and is never moved again.
COPY layers/toolkit/ /opt/strata/
COPY layers/ggml/ /opt/strata/
COPY layers/engine/ /opt/strata/
COPY layers/bin/ /opt/strata/
ENV LD_LIBRARY_PATH=/opt/strata:/usr/local/nvidia/lib:/usr/local/nvidia/lib64
WORKDIR /opt/strata
ENTRYPOINT ["/opt/strata/strata-dsv41"]
