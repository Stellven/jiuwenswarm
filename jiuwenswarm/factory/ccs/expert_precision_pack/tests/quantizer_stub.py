"""Stand-in for `llama-quantize` in the tests: quantizes every tensor of the input to Q8_0 with gguf-py.

It accepts the argument shape of the stock tool (`--tensor-type <regex>=<type> input output <ftype>`) and honours
only the Q8_0 type; it exists so the pack writer's command construction and data flow run without llama.cpp.
"""
import os
import sys

if os.environ.get("GGUF_PY"):
    sys.path.insert(0, os.environ["GGUF_PY"])
import gguf
from gguf.quants import quantize

args = sys.argv[1:]
assert args[0] == "--tensor-type" and args[1].endswith("=q8_0"), args
source, target = args[2], args[3]
reader = gguf.GGUFReader(source)
writer = gguf.GGUFWriter(target, arch=str(reader.get_field("general.architecture").contents()))
for field in reader.fields.values():
    if field.name.startswith(("GGUF.", "split.")) or field.name == "general.architecture":
        continue
    vtype = field.types[0]
    sub = field.types[-1] if vtype == gguf.GGUFValueType.ARRAY else None
    writer.add_key_value(field.name, field.contents(), vtype, sub_type=sub)
for tensor in reader.tensors:
    data = tensor.data.astype("float32")
    writer.add_tensor(tensor.name, quantize(data, gguf.GGMLQuantizationType.Q8_0), raw_dtype=gguf.GGMLQuantizationType.Q8_0)
writer.write_header_to_file()
writer.write_kv_data_to_file()
writer.write_tensors_to_file()
writer.close()
