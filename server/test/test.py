import librosa
from transformers import pipeline

LOCAL_MODEL_DIR = r"D:\Soft\code\project\voice\i2s_es7210_tdm\tools\server\model\shot-audio-classification"
# ----------------------

audio_classifier = pipeline(
    task="zero-shot-audio-classification",
    model=LOCAL_MODEL_DIR,
    device=0,   # GPU写0；CPU改为 -1
    local_files_only=True  # 强制不走huggingface网络，纯本地加载
)

# ========== 修改这里为你的wav文件路径 ==========
wav_path = r"C:\Users\gehezhan\Desktop\server\recordings\344-3-1-0.wav"

# CLAP模型要求采样率 48000，librosa自动重采样
audio_array, sr = librosa.load(wav_path, sr=48000)

# 候选标签：英文优先（模型训练是英文数据）
candidate_labels = [
    "dog barking",        # 狗叫
    "cat meowing",        # 猫叫
    "human speech",       # 人说话
    "people arguing",     # 吵架
    "people shouting",    # 大喊
    "background noise",   # 背景噪音
    "music",              # 音乐
    "silence"             # 静音
]

# 推理
result = audio_classifier(audio_array, candidate_labels=candidate_labels)

# 打印结果
print("====识别结果====")
for item in result:
    print(f"{item['label']:20} score: {item['score']:.4f}")
