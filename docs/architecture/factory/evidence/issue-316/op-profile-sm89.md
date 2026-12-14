# CUDA decode profile

{
  "candidate": "bluezone-seed-4767f8f5a26a-tuned",
  "timing_source": "nsys_decode_trace",
  "dram_source": "gguf_model",
  "achieved_gbps": 461.1682144747022,
  "peak_gbps": 736.0,
  "bottleneck": "memory_bw",
  "op_pct_from_top_kernels": {
    "MUL_MAT": 56.7948719525064,
    "QUANTIZE": 7.087792789677484,
    "OTHER": 6.9418849751680405,
    "RMS_NORM": 5.6034820629801505,
    "MUL_MAT_ID": 3.920108140480674,
    "SSM_SCAN": 0.7094105095209268
  },
  "top_kernels": [
    {
      "op_type": "MUL_MAT",
      "pct_of_decode": 20.433496935263804,
      "total_us": 22102.846,
      "name": "void mul_mat_vec_q<(ggml_type)12, (int)1, (bool)1, (bool)1, (bool)0>(const void *, const void *, const int *, ggml_cuda_mm_fusion_args_device, float *, unsigned"
    },
    {
      "op_type": "MUL_MAT",
      "pct_of_decode": 15.385523644340633,
      "total_us": 16642.47,
      "name": "void mul_mat_vec_q<(ggml_type)12, (int)1, (bool)0, (bool)1, (bool)0>(const void *, const void *, const int *, ggml_cuda_mm_fusion_args_device, float *, unsigned"
    },
    {
      "op_type": "MUL_MAT",
      "pct_of_decode": 10.352586916023569,
      "total_us": 11198.359,
      "name": "void mul_mat_vec_q<(ggml_type)14, (int)1, (bool)0, (bool)1, (bool)0>(const void *, const void *, const int *, ggml_cuda_mm_fusion_args_device, float *, unsigned"
    },
    {
      "op_type": "QUANTIZE",
      "pct_of_decode": 7.087792789677484,
      "total_us": 7666.842,
      "name": "quantize_q8_1(const float *, void *, long, long, long, long, long, unsigned int, uint3)"
    },
    {
      "op_type": "MUL_MAT",
      "pct_of_decode": 5.8589455423035455,
      "total_us": 6337.602,
      "name": "void mul_mat_vec_q<(ggml_type)12, (int)1, (bool)0, (bool)0, (bool)0>(const void *, const void *, const int *, ggml_cuda_mm_fusion_args_device, float *, unsigned"
    },
    {
      "op_type": "RMS_NORM",
      "pct_of_decode": 3.6294397831613963,
      "total_us": 3925.953,
      "name": "void rms_norm_f32<float, (int)512, (int)1, (bool)1, (bool)1, (bool)0, (bool)0, float>(const T1 *, T1 *, int, int, int, long, long, long, float, const float *, l"
    },
    {
      "op_type": "OTHER",
      "pct_of_decode": 3.545036270749798,
      "total_us": 3834.654,
      "name": "mamba_block_decode(const float3 *, const float *, const float4 *, const float *, float3 *, const float *, const float *, const float *, const float *, const flo"
    },
    {
      "op_type": "MUL_MAT",
      "pct_of_decode": 2.414924649533688,
      "total_us": 2612.216,
      "name": "void mul_mat_vec_f<float, float, (int)1, (int)256, (bool)0, (bool)0>(const T1 *, const float *, const int *, ggml_cuda_mm_fusion_args_device, float *, int, uint"
    }
  ],
  "recommended_cc_targets": [
    {
      "cc_id": "backend.build_quantized_matmul_kernel",
      "slot": "quantized_matmul_kernel"
    }
  ],
  "capture_decode_tokens": 32,
  "runtime": {
    "speculation": {
      "batch": 8,
      "lookup": 4,
      "mode": "ngram-mod"
    },
    "switches": {
      "LLAMA_GQA_ROPE_OPT": true,
      "LLAMA_M6_MAMBA_BATCH_MATH": true,
      "LLAMA_MAMBA_BLOCK_FUSE": true,
      "LLAMA_MOE_FUSE_V2": true
    }
  },
  "runtime_settings": {
    "path": "factory-bluezone-runtime.json",
    "boolean_switches": [
      "LLAMA_BLUEZONE_CUDA_DECODE",
      "LLAMA_GQA_ROPE_OPT",
      "LLAMA_M6_MAMBA_BATCH_MATH",
      "LLAMA_MAMBA_BLOCK_FUSE",
      "LLAMA_MOE_FUSE_V2"
    ],
    "speculation": {
      "modes": [
        "ngram-mod",
        "ngram-cache",
        "ngram-simple",
        "ngram-map-k"
      ],
      "batch_range": [
        2,
        8
      ],
      "optional": [
        "lookup",
        "exact"
      ]
    }
  }
}
