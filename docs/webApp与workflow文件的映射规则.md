一、映射规则定义
1.1 定位方式
node_id：workflow 中节点的唯一标识（JSON 中的 id 字段）。

input_name：节点 inputs 数组中某个输入的名称（name 字段），该输入必须包含 widget 字段（表示这是一个可通过 UI 调整的小部件）。

1.2 值的读写
数组型 widgets_values（大多数节点）：widgets_values 是一个数组，其顺序与 inputs 中带有 widget 的输入顺序一致。修改时需根据 input_name 在 inputs 中的索引位置更新数组对应项。

对象型 widgets_values（如 VHS_VideoCombine 节点）：widgets_values 是一个对象，直接以 input_name 作为键名进行读写。

1.3 字段类型映射
ComfyUI 输入类型	映射为外部类型	说明
STRING	STRING	普通文本，如提示词
INT	INT	整数，如种子、步数
FLOAT	FLOAT	浮点数，如 CFG、强度
COMBO	COMBO	下拉选择，值需在选项列表中（选项列表需另行获取）
BOOLEAN	BOOLEAN	布尔值，true/false
IMAGEUPLOAD	IMAGE	图片上传，用户上传后得到文件名，填入对应字段
其他（如 PATH）	暂不考虑	通常不是外部输入
二、可编辑节点输入完整列表
以下是根据你提供的 workflow 提取的所有可编辑输入。每个条目包含：

node_id：节点 ID

node_type：节点类型（便于识别）

input_name：输入名称

field_type：外部字段类型

default：默认值（取自 workflow 中的 widgets_values）

注意：

默认值中的长文本已适当截断，实际使用时保持原样。

对于 COMBO 类型，默认值仅为示例，实际可选列表需从 ComfyUI 节点定义中获取。

图片上传（IMAGEUPLOAD）类型的输入，外部应视为 IMAGE，用户上传后系统将文件名填入对应的 input_name。

json
[
  {"node_id": 225, "node_type": "UnetLoaderGGUF", "input_name": "unet_name", "field_type": "COMBO", "default": "wan2.2_i2v_high_noise_14B_Q8_0.gguf"},
  {"node_id": 235, "node_type": "CLIPTextEncode", "input_name": "text", "field_type": "STRING", "default": "色调艳丽，过曝，静态，细节模糊不清，字幕，风格，作品，画作，画面，静止，整体发灰，最差质量，低质量，JPEG压缩残留，丑陋的，残缺的，多余的手指，画得不好的手部，画得不好的脸部，畸形的，毁容的，形态畸形的肢体，手指融合，静止不动的画面，杂乱的背景，三条腿，背景人很多，倒着走, censored, mosaic censoring, bar censor, pixelated, glowing, bloom, blurry, day, out of focus, low detail, bad anatomy, ugly, overexposed, underexposed, distorted face, extra limbs, cartoonish, 3d render artifacts, duplicate people, unnatural lighting, bad composition, missing shadows, low resolution, poorly textured, glitch, noise, grain, static, motionless, still frame, overall grayish, worst quality, low quality, JPEG compression artifacts, subtitles, stylized, artwork, painting, illustration, cluttered background, many people in background, three legs, walking backward, zoom out, zoom in, mouth speaking, moving mouth, talking, speaking, mute speaking, unnatural skin tone, discolored eyelid, red eyelids, red upper eyelids, no red eyeshadow, closed eyes, no wide-open innocent eyes, poorly drawn hands, extra fingers, fused fingers, poorly drawn face, deformed, disfigured, malformed limbs, thighs, fog, mist, voluminous eyelashes, blush,"},
  {"node_id": 236, "node_type": "CLIPVisionEncode", "input_name": "crop", "field_type": "COMBO", "default": "none"},
  {"node_id": 241, "node_type": "UnetLoaderGGUF", "input_name": "unet_name", "field_type": "COMBO", "default": "wan2.2_i2v_low_noise_14B_Q8_0.gguf"},
  {"node_id": 246, "node_type": "ModelSamplingSD3", "input_name": "shift", "field_type": "FLOAT", "default": 8.0},
  {"node_id": 247, "node_type": "ModelSamplingSD3", "input_name": "shift", "field_type": "FLOAT", "default": 8.0},
  {"node_id": 248, "node_type": "MultiplePathsInput", "input_name": "inputcount", "field_type": "INT", "default": 2},
  {"node_id": 258, "node_type": "CLIPLoader", "input_name": "clip_name", "field_type": "COMBO", "default": "nsfw_wan_umt5-xxl_fp8_scaled.safetensors"},
  {"node_id": 258, "node_type": "CLIPLoader", "input_name": "type", "field_type": "COMBO", "default": "wan"},
  {"node_id": 258, "node_type": "CLIPLoader", "input_name": "device", "field_type": "COMBO", "default": "default"},
  {"node_id": 259, "node_type": "VAELoader", "input_name": "vae_name", "field_type": "COMBO", "default": "wan_2.1_vae.safetensors"},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "add_noise", "field_type": "COMBO", "default": "enable"},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "noise_seed", "field_type": "INT", "default": 139277745544889},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "steps", "field_type": "INT", "default": 8},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "cfg", "field_type": "FLOAT", "default": 1},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "sampler_name", "field_type": "COMBO", "default": "euler_ancestral"},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "scheduler", "field_type": "COMBO", "default": "simple"},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "start_at_step", "field_type": "INT", "default": 0},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "end_at_step", "field_type": "INT", "default": 4},
  {"node_id": 255, "node_type": "KSamplerAdvanced", "input_name": "return_with_leftover_noise", "field_type": "COMBO", "default": "enable"},
  {"node_id": 265, "node_type": "WanImageToVideo", "input_name": "width", "field_type": "INT", "default": 832},
  {"node_id": 265, "node_type": "WanImageToVideo", "input_name": "height", "field_type": "INT", "default": 480},
  {"node_id": 265, "node_type": "WanImageToVideo", "input_name": "length", "field_type": "INT", "default": 97},
  {"node_id": 265, "node_type": "WanImageToVideo", "input_name": "batch_size", "field_type": "INT", "default": 1},
  {"node_id": 263, "node_type": "JWInteger", "input_name": "value", "field_type": "INT", "default": 81},
  {"node_id": 268, "node_type": "LoraLoaderModelOnly", "input_name": "lora_name", "field_type": "COMBO", "default": "BounceHighWan2_2.safetensors"},
  {"node_id": 268, "node_type": "LoraLoaderModelOnly", "input_name": "strength_model", "field_type": "FLOAT", "default": 1},
  {"node_id": 270, "node_type": "LoraLoaderModelOnly", "input_name": "lora_name", "field_type": "COMBO", "default": "wan2.2-i2v-high-pov-insertion-v1.0.safetensors"},
  {"node_id": 270, "node_type": "LoraLoaderModelOnly", "input_name": "strength_model", "field_type": "FLOAT", "default": 1},
  {"node_id": 267, "node_type": "LoraLoaderModelOnly", "input_name": "lora_name", "field_type": "COMBO", "default": "NSFW-22-L-e8.safetensors"},
  {"node_id": 267, "node_type": "LoraLoaderModelOnly", "input_name": "strength_model", "field_type": "FLOAT", "default": 1},
  {"node_id": 269, "node_type": "LoraLoaderModelOnly", "input_name": "lora_name", "field_type": "COMBO", "default": "BounceLowWan2_2.safetensors"},
  {"node_id": 269, "node_type": "LoraLoaderModelOnly", "input_name": "strength_model", "field_type": "FLOAT", "default": 1},
  {"node_id": 271, "node_type": "LoraLoaderModelOnly", "input_name": "lora_name", "field_type": "COMBO", "default": "wan2.2-i2v-low-pov-insertion-v1.0.safetensors"},
  {"node_id": 271, "node_type": "LoraLoaderModelOnly", "input_name": "strength_model", "field_type": "FLOAT", "default": 1},
  {"node_id": 272, "node_type": "Switch", "input_name": "Path", "field_type": "INT", "default": 1},
  {"node_id": 242, "node_type": "UNETLoader", "input_name": "unet_name", "field_type": "COMBO", "default": "smoothMixWan22I2V14B_i2vHigh.safetensors"},
  {"node_id": 242, "node_type": "UNETLoader", "input_name": "weight_dtype", "field_type": "COMBO", "default": "default"},
  {"node_id": 243, "node_type": "UNETLoader", "input_name": "unet_name", "field_type": "COMBO", "default": "smoothMixWan22I2V14B_i2vLow.safetensors"},
  {"node_id": 243, "node_type": "UNETLoader", "input_name": "weight_dtype", "field_type": "COMBO", "default": "default"},
  {"node_id": 234, "node_type": "CLIPVisionLoader", "input_name": "clip_name", "field_type": "COMBO", "default": "wan21NSFWClipVisionH_v10.safetensors"},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "aspect_ratio", "field_type": "COMBO", "default": "original"},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "proportional_width", "field_type": "INT", "default": 1},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "proportional_height", "field_type": "INT", "default": 1},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "fit", "field_type": "COMBO", "default": "crop"},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "method", "field_type": "COMBO", "default": "lanczos"},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "round_to_multiple", "field_type": "COMBO", "default": "16"},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "scale_to_side", "field_type": "COMBO", "default": "longest"},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "scale_to_length", "field_type": "INT", "default": 960},
  {"node_id": 231, "node_type": "LayerUtility: ImageScaleByAspectRatio V2", "input_name": "background_color", "field_type": "STRING", "default": "#000000"},
  {"node_id": 215, "node_type": "LoadImage", "input_name": "image", "field_type": "IMAGE", "default": "59547222b7d9f9c062b69e1856bcd1b917049f6dc238b522ac815868d6d18a82.png"},
  {"node_id": 215, "node_type": "LoadImage", "input_name": "upload", "field_type": "IMAGE", "default": "image"},  // 上传专用，用户上传后自动填充 image
  {"node_id": 224, "node_type": "CR Prompt Text", "input_name": "prompt", "field_type": "STRING", "default": "女人正画面优雅地迈步，白色百褶短裙随之轻轻摆动，裙摆如波浪般微微上下摆动，露出她修长匀称的双腿。她的臀部在红色紧身上衣的包裹下，呈现出诱人的弧线，随着步伐的推进，臀肉轻柔地颤动，每一次落步都带动臀部和大腿的肌肉微微弹跳，富有弹性，仿佛在节奏中律动。镜头平稳跟随她的身影，焦点锁定在她性感的臀部上，裙子在行走中持续摇曳，层层褶皱交叠起伏，强调着臀部的圆润轮廓和每一次细微的抖动，直至画面定格在结束帧，臀部停顿在轻柔的余韵中。"},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "add_noise", "field_type": "COMBO", "default": "disable"},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "noise_seed", "field_type": "INT", "default": 0},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "steps", "field_type": "INT", "default": 8},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "cfg", "field_type": "FLOAT", "default": 1},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "sampler_name", "field_type": "COMBO", "default": "euler_ancestral"},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "scheduler", "field_type": "COMBO", "default": "simple"},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "start_at_step", "field_type": "INT", "default": 4},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "end_at_step", "field_type": "INT", "default": 10000},
  {"node_id": 254, "node_type": "KSamplerAdvanced", "input_name": "return_with_leftover_noise", "field_type": "COMBO", "default": "disable"},
  {"node_id": 257, "node_type": "CLIPTextEncode", "input_name": "text", "field_type": "STRING", "default": ""},
  {"node_id": 249, "node_type": "ImageScaleBy", "input_name": "upscale_method", "field_type": "COMBO", "default": "bicubic"},
  {"node_id": 249, "node_type": "ImageScaleBy", "input_name": "scale_by", "field_type": "FLOAT", "default": 2.0},
  {"node_id": 240, "node_type": "Pick From Batch (mtb)", "input_name": "from_direction", "field_type": "COMBO", "default": "end"},
  {"node_id": 240, "node_type": "Pick From Batch (mtb)", "input_name": "count", "field_type": "INT", "default": 1},
  {"node_id": 244, "node_type": "LoraLoaderModelOnly", "input_name": "lora_name", "field_type": "COMBO", "default": null},
  {"node_id": 244, "node_type": "LoraLoaderModelOnly", "input_name": "strength_model", "field_type": "FLOAT", "default": 1},
  {"node_id": 245, "node_type": "LoraLoaderModelOnly", "input_name": "lora_name", "field_type": "COMBO", "default": null},
  {"node_id": 245, "node_type": "LoraLoaderModelOnly", "input_name": "strength_model", "field_type": "FLOAT", "default": 1},
  {"node_id": 266, "node_type": "LoraLoaderModelOnly", "input_name": "lora_name", "field_type": "COMBO", "default": "NSFW-22-H-e8.safetensors"},
  {"node_id": 266, "node_type": "LoraLoaderModelOnly", "input_name": "strength_model", "field_type": "FLOAT", "default": 1},
  {"node_id": 291, "node_type": "PrimitiveFloat", "input_name": "value", "field_type": "FLOAT", "default": 0.5},
  {"node_id": 289, "node_type": "Int", "input_name": "value", "field_type": "INT", "default": 10},
  {"node_id": 292, "node_type": "wanBlock_Swap", "input_name": "blocks_to_swap", "field_type": "INT", "default": 20},
  {"node_id": 292, "node_type": "wanBlock_Swap", "input_name": "offload_img_emb", "field_type": "BOOLEAN", "default": false},
  {"node_id": 292, "node_type": "wanBlock_Swap", "input_name": "offload_txt_emb", "field_type": "BOOLEAN", "default": false},
  {"node_id": 292, "node_type": "wanBlock_Swap", "input_name": "use_non_blocking", "field_type": "BOOLEAN", "default": false},
  {"node_id": 284, "node_type": "Switch", "input_name": "Path", "field_type": "INT", "default": 1},
  {"node_id": 226, "node_type": "JWInteger", "input_name": "value", "field_type": "INT", "default": 832},
  {"node_id": 196, "node_type": "VHS_VideoCombine", "input_name": "frame_rate", "field_type": "FLOAT", "default": 1},
  {"node_id": 196, "node_type": "VHS_VideoCombine", "input_name": "loop_count", "field_type": "INT", "default": 0},
  {"node_id": 196, "node_type": "VHS_VideoCombine", "input_name": "filename_prefix", "field_type": "STRING", "default": "AnimateDiff"},
  {"node_id": 196, "node_type": "VHS_VideoCombine", "input_name": "format", "field_type": "COMBO", "default": "image/webp"},
  {"node_id": 196, "node_type": "VHS_VideoCombine", "input_name": "pingpong", "field_type": "BOOLEAN", "default": false},
  {"node_id": 196, "node_type": "VHS_VideoCombine", "input_name": "save_output", "field_type": "BOOLEAN", "default": false},
  {"node_id": 196, "node_type": "VHS_VideoCombine", "input_name": "no_preview", "field_type": "BOOLEAN", "default": true},
  {"node_id": 250, "node_type": "VHS_VideoCombine", "input_name": "frame_rate", "field_type": "FLOAT", "default": 16},
  {"node_id": 250, "node_type": "VHS_VideoCombine", "input_name": "loop_count", "field_type": "INT", "default": 0},
  {"node_id": 250, "node_type": "VHS_VideoCombine", "input_name": "filename_prefix", "field_type": "STRING", "default": "AnimateDiff"},
  {"node_id": 250, "node_type": "VHS_VideoCombine", "input_name": "format", "field_type": "COMBO", "default": "video/h264-mp4"},
  {"node_id": 250, "node_type": "VHS_VideoCombine", "input_name": "pingpong", "field_type": "BOOLEAN", "default": false},
  {"node_id": 250, "node_type": "VHS_VideoCombine", "input_name": "save_output", "field_type": "BOOLEAN", "default": true},
  {"node_id": 250, "node_type": "VHS_VideoCombine", "input_name": "no_preview", "field_type": "BOOLEAN", "default": false},
  {"node_id": 195, "node_type": "VHS_SelectFilename", "input_name": "index", "field_type": "INT", "default": -1},
  {"node_id": 293, "node_type": "CompressImages", "input_name": "filename_prefix", "field_type": "STRING", "default": "ComfyUI"},
  {"node_id": 293, "node_type": "CompressImages", "input_name": "image_format", "field_type": "COMBO", "default": "PNG"},
  {"node_id": 293, "node_type": "CompressImages", "input_name": "password", "field_type": "STRING", "default": ""}
]
三、使用说明
任务提交：客户端在调用 POST /api/v1/task 时，可通过 nodeInfoList 数组指定要修改的节点输入。每个元素包含 nodeId 和 fieldName（即上述 input_name）以及 fieldValue。

图片上传：对于 field_type 为 IMAGE 的输入，应先调用上传接口获取 fileName，然后将该文件名作为 fieldValue 传入。

默认值：如果用户未指定某输入，系统应使用上述默认值（或保留 workflow 原始值）。

COMBO 类型：默认值仅为示例，实际可选列表需要从 ComfyUI 节点定义中获取（可通过解析节点目录或预置）。

以上映射规则可直接用于实现与 RunningHub 兼容的节点覆盖逻辑。