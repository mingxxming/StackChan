import os
import re
import subprocess
import json


def expose_preview_image_to_llm(xiaozhi_path):
    """把 self.screen.preview_image 从 user-only 改为 LLM 可见的普通工具。

    官方 xiaozhi-esp32 把 preview_image 注册为 AddUserOnlyTool，tools/list 会对
    LLM 隐藏它，导致对话里无法让 LLM 正规调用它把单词卡图片显示到屏幕。
    这里在官方 patch 应用后精确替换该处的 AddUserOnlyTool 为 AddTool。
    幂等：已是 AddTool 则跳过；状态异常则报错，绝不静默跳过。
    """
    target = os.path.join(xiaozhi_path, "main", "mcp_server.cc")
    if not os.path.isfile(target):
        raise RuntimeError(f"mcp_server.cc 不存在: {target}，无法改 preview_image 可见性")
    src = open(target, encoding="utf-8").read()

    already = re.search(r'AddTool\(\s*"self\.screen\.preview_image"', src)
    user_only = re.search(r'AddUserOnlyTool\(\s*"self\.screen\.preview_image"', src)

    if user_only and not already:
        new_src = re.sub(
            r'AddUserOnlyTool(\(\s*"self\.screen\.preview_image")',
            r'AddTool\1',
            src,
            count=1,
        )
        open(target, "w", encoding="utf-8").write(new_src)
        print(f"OK: self.screen.preview_image -> AddTool (LLM 可见) -> {target}")
        return
    if already and not user_only:
        print(f"SKIP: self.screen.preview_image 已是 AddTool -> {target}")
        return
    raise RuntimeError(
        f"preview_image 注册状态异常: user_only={bool(user_only)}, already={bool(already)}; "
        f"源码结构可能已变，拒绝静默跳过"
    )


def fix_preview_image_jpeg_decode(xiaozhi_path):
    """修复 preview_image 下载 JPEG 后无法上屏的问题。

    官方 xiaozhi-esp32 的 preview_image 用 `LvglAllocatedImage(data, size)` 构造，
    其内部调用 `lv_image_decoder_get_info()` 识别图片。但本固件未启用 LVGL 的
    JPEG 解码器（LV_USE_TJPGD / LV_USE_LIBJPEG_TURBO 都未开），导致标准 JPEG
    被判为 "Failed to get image info" / "Downloaded image is invalid"。

    StackChan World App 自带 `jpeg_dec::decode_to_lvgl()`（用 esp_jpeg_dec 把
    JPEG 解码成 RGB565），官方"拍照显示"走的就是它。这里把 preview_image 的
    图片构造改成同一套解码逻辑，直接构造带 width/height/stride/color_format 的
    LvglAllocatedImage（该构造函数不调用 lv_image_decoder_get_info）。

    幂等：已替换则跳过；找不到目标代码则报错，绝不静默跳过。
    """
    target = os.path.join(xiaozhi_path, "main", "mcp_server.cc")
    src = open(target, encoding="utf-8").read()

    if "Failed to open JPEG decoder" in src:
        print(f"SKIP: preview_image 已改用 esp_jpeg_dec -> {target}")
        return

    # 1) 补 include（v2.5.2 的锚点是 lvgl_image.h）
    anchor = '#include "lvgl_image.h"'
    if "#include <esp_jpeg_dec.h>" not in src:
        if anchor not in src:
            raise RuntimeError(f"找不到 include 锚点 {anchor!r} -> {target}")
        src = src.replace(
            anchor,
            "#include <esp_jpeg_dec.h>\n#include <esp_heap_caps.h>\n" + anchor,
            1,
        )

    # 2) 替换图片构造块（v2.5.2 原文，data 是 unique_ptr，用 get()/release()）
    old = (
        "auto image = std::make_unique<LvglAllocatedImage>(data.release(), total_read);\n"
        "                if (!image->IsValid()) {\n"
        '                    return std::unexpected("Downloaded image is invalid: " + url);\n'
        "                }\n"
        "                display->SetPreviewImage(std::move(image));"
    )
    new = """// Decode JPEG with ESP-IDF esp_jpeg_dec. This firmware's LVGL has no
                // JPEG decoder enabled (LV_USE_TJPGD / LV_USE_LIBJPEG_TURBO off), so
                // LvglAllocatedImage(data, size) stays invalid at lv_image_decoder_get_info().
                jpeg_dec_config_t jcfg = DEFAULT_JPEG_DEC_CONFIG();
                jcfg.output_type = JPEG_PIXEL_FORMAT_RGB565_LE;
                jpeg_dec_handle_t jdec = nullptr;
                if (jpeg_dec_open(&jcfg, &jdec) != JPEG_ERR_OK) {
                    return std::unexpected("Failed to open JPEG decoder: " + url);
                }
                jpeg_dec_io_t jio = {0};
                jio.inbuf = reinterpret_cast<uint8_t*>(data.get());
                jio.inbuf_len = total_read;
                jpeg_dec_header_info_t jinfo = {0};
                if (jpeg_dec_parse_header(jdec, &jio, &jinfo) != JPEG_ERR_OK) {
                    jpeg_dec_close(jdec);
                    return std::unexpected("Failed to parse JPEG header: " + url);
                }
                size_t out_size = (size_t)jinfo.width * jinfo.height * 2;
                uint8_t* out_buf = (uint8_t*)heap_caps_aligned_alloc(
                    16, out_size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
                if (!out_buf) {
                    out_buf = (uint8_t*)heap_caps_aligned_alloc(
                        16, out_size, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
                }
                if (!out_buf) {
                    jpeg_dec_close(jdec);
                    return std::unexpected("Failed to allocate decoded image buffer: " + url);
                }
                jio.outbuf = out_buf;
                auto jret = jpeg_dec_process(jdec, &jio);
                jpeg_dec_close(jdec);
                if (jret != JPEG_ERR_OK) {
                    heap_caps_free(out_buf);
                    return std::unexpected("Failed to decode JPEG: " + url);
                }
                // data (unique_ptr) frees the raw JPEG on return; out_buf ownership
                // transfers to LvglAllocatedImage (6-arg ctor, no decoder_get_info).
                auto image = std::make_unique<LvglAllocatedImage>(
                    out_buf, out_size, jinfo.width, jinfo.height,
                    jinfo.width * 2, LV_COLOR_FORMAT_RGB565);
                display->SetPreviewImage(std::move(image));"""
    if old not in src:
        raise RuntimeError(
            f"找不到 preview_image 的 LvglAllocatedImage 构造代码，拒绝静默跳过 -> {target}"
        )
    src = src.replace(old, new, 1)
    open(target, "w", encoding="utf-8").write(src)
    print(f"OK: preview_image 改用 esp_jpeg_dec 解码 -> {target}")


def set_preview_image_duration(xiaozhi_path):
    """把图片上屏显示时长从 5 秒改为 10 秒。

    lcd_display.h 里的 PREVIEW_IMAGE_DURATION_MS 宏被主显示路径和 Otto 板显示
    路径共用，所有经 self.screen.preview_image 上屏的图片（单词卡/音符卡/绘图）
    都走它。改这一个宏即可"全部图片"生效。

    幂等：已是 10000 则 SKIP；宏不存在则报错，绝不静默跳过。
    """
    target = os.path.join(xiaozhi_path, "main", "display", "lcd_display.h")
    if not os.path.isfile(target):
        raise RuntimeError(f"lcd_display.h 不存在: {target}，无法改图片显示时长")
    src = open(target, encoding="utf-8").read()

    if re.search(r"#define\s+PREVIEW_IMAGE_DURATION_MS\s+10000\b", src):
        print(f"SKIP: 图片显示时长已是 10000ms -> {target}")
        return
    if re.search(r"#define\s+PREVIEW_IMAGE_DURATION_MS\s+5000\b", src):
        new_src = re.sub(
            r"(#define\s+PREVIEW_IMAGE_DURATION_MS\s+)5000\b",
            r"\g<1>10000",
            src,
            count=1,
        )
        open(target, "w", encoding="utf-8").write(new_src)
        print(f"OK: 图片显示时长 5000ms -> 10000ms -> {target}")
        return
    raise RuntimeError(f"找不到 PREVIEW_IMAGE_DURATION_MS 5000 宏，拒绝静默跳过 -> {target}")


def add_audio_play_url_tool(xiaozhi_path):
    """新增 self.audio.play_url 工具：下载 URL 的 OGG/Opus 音频并播放。

    背景：设备固件原本只有音量控制和打包音效（PlaySound 吃 OGG/Opus），没有
    播放任意 URL 音频的工具。MCP audio content 直返 WAV 会触发云端 WebSocket
    1009 (message too big) 断连，故改在固件侧提供 play_url 工具。

    实现要点：
    - 下载写法照抄 preview_image 的 CreateHttp/Open/Read/Close；
    - 播放复用 Application::GetInstance().GetAudioService().PlaySound(ogg)，
      该接口直接吃内存中的 OGG/Opus 数据（OggDemuxer.Process）；
    - 注入到 AddCommonTools() 内、tools_ 合并之前，用 AddTool 注册（LLM 可见）。

    幂等：已注册则 SKIP；找不到锚点则报错，绝不静默跳过。
    """
    target = os.path.join(xiaozhi_path, "main", "mcp_server.cc")
    if not os.path.isfile(target):
        raise RuntimeError(f"mcp_server.cc 不存在: {target}，无法加 play_url 工具")
    src = open(target, encoding="utf-8").read()

    if '"self.audio.play_url"' in src:
        print(f"SKIP: self.audio.play_url 已注册 -> {target}")
        return

    # include 补充：heap_caps 分配下载缓冲（preview_image 也用同样的头文件，
    # v2.5.2 通过 esp_heap_caps.h 间接引入，这里显式补 header 保险）
    anchor = '#include "application.h"'
    if "#include <esp_heap_caps.h>" not in src:
        if anchor not in src:
            raise RuntimeError(f"找不到 include 锚点 {anchor!r} -> {target}")
        src = src.replace(anchor, "#include <esp_heap_caps.h>\n" + anchor, 1)

    # 工具注册代码块：插在 AddCommonTools 的 "Restore the original tools list" 之前
    inject_anchor = "    // Restore the original tools list to the end of the tools list"
    if inject_anchor not in src:
        raise RuntimeError(f"找不到 AddCommonTools 注入锚点 -> {target}")

    tool_code = r'''    // [custom] Download and play an OGG/Opus audio file from a URL (e.g. piano notes).
    // The URL must be a publicly reachable HTTP(S) endpoint serving OGG/Opus audio.
    AddTool("self.audio.play_url",
            "Download and play an audio file from a URL. The audio must be in OGG/Opus "
            "format. Use this to play piano notes or other sounds. Parameter: url = a "
            "publicly reachable HTTP URL ending in .ogg.",
            PropertyList({Property("url", kPropertyTypeString)}),
            [](const PropertyList& properties) -> ToolResult {
                auto url = properties["url"].value<std::string>();
                auto http = Board::GetInstance().GetNetwork()->CreateHttp(10);
                if (auto opened = http->Open("GET", url); !opened) {
                    return std::unexpected("Failed to open URL: " + url + " (" +
                                           opened.error().ToString() + ")");
                }
                auto status_code = http->GetStatusCode();
                if (!status_code || *status_code != 200) {
                    http->Close();
                    return std::unexpected("Unexpected status code for audio: " + url);
                }
                size_t content_length = http->GetBodyLength();
                if (content_length == 0 || content_length > 2 * 1024 * 1024) {
                    http->Close();
                    return std::unexpected("Invalid audio size: " + std::to_string(content_length));
                }
                std::string ogg(content_length, '\0');
                size_t total_read = 0;
                while (total_read < content_length) {
                    auto ret = http->Read(ogg.data() + total_read, content_length - total_read);
                    if (!ret || *ret == 0) {
                        break;
                    }
                    total_read += *ret;
                }
                http->Close();
                ogg.resize(total_read);
                if (total_read == 0) {
                    return std::unexpected("Empty audio downloaded: " + url);
                }
                Application::GetInstance().GetAudioService().PlaySound(ogg);
                return true;
            });

'''
    src = src.replace(inject_anchor, tool_code + inject_anchor, 1)
    open(target, "w", encoding="utf-8").write(src)
    print(f"OK: 新增 self.audio.play_url 工具 -> {target}")


def gate_idle_motion_on_awake_state(script_dir):
    """待机时不转头，唤醒后才转头（反转 IdleMotionModifier 的启用时机）。

    根因：World App 的 stackchan_display.cc::SetStatus() 原本在 STANDBY(待机)
    时创建 IdleMotionModifier（每 4~12 秒随机环视转头），在 LISTENING/SPEAKING
    (唤醒) 时移除。所以表现是"待机一直转、唤醒后反而不转"，与期望相反。

    这个待机动画走 motion.lookAtNormalized/moveWithSpeed 直接驱动舵机，完全
    不经过 MCP，故之前在 McpServer::DoToolCall 拦 set_head_angles 无效（已撤销）。

    改法：对调 SetStatus 里 is_idle 分支的"创建/移除 idle modifier"逻辑——
    待机时移除（pause），唤醒后创建（resume）。_is_xiaozhi_idle 的赋值保持
    不变（hal.cpp 用它控制 update 循环降频，语义不能动）。

    目标文件是 fork 仓库自己的 firmware/main/hal/board/stackchan_display.cc，
    不在 xiaozhi-esp32 子模块里，故在 fetch_dependencies() 里单独调用。
    幂等：已注入则 SKIP；找不到锚点则报错，绝不静默跳过。
    """
    target = os.path.join(script_dir, "main", "hal", "board", "stackchan_display.cc")
    if not os.path.isfile(target):
        raise RuntimeError(f"stackchan_display.cc 不存在: {target}，无法改待机转头")
    src = open(target, encoding="utf-8").read()

    if "Standby: pause idle motion" in src:
        print(f"SKIP: 待机转头闸门已注入 -> {target}")
        return

    old = '''    if (is_idle) {
        // Start idle motion
        ESP_LOGW(TAG, "Start idle motion");
        if (idle_motion_modifier_id_ < 0) {
            if (idle_motion_level_ > 0) {
                CreateIdleMotionModifier();
            }
            idle_expression_modifier_id_ = stackchan.addModifier(std::make_unique<IdleExpressionModifier>());
        }

        _is_xiaozhi_idle = true;
    } else {
        // Stop idle motion
        ESP_LOGW(TAG, "Stop idle motion");
        if (idle_motion_modifier_id_ >= 0) {
            stackchan.removeModifier(idle_motion_modifier_id_);
            idle_motion_modifier_id_ = -1;
            stackchan.removeModifier(idle_expression_modifier_id_);
            idle_expression_modifier_id_ = -1;
        }

        // if (!is_listening) {
        //     // Return to default pose
        //     motion.pitchServo().moveWithSpeed(200, 350);
        //     motion.yawServo().moveWithSpeed(0, 350);
        // }

        _is_xiaozhi_idle = false;
    }'''
    new = '''    if (is_idle) {
        // [custom] Standby: pause idle motion -> no random head turning while asleep.
        ESP_LOGW(TAG, "Standby: pause idle motion");
        if (idle_motion_modifier_id_ >= 0) {
            stackchan.removeModifier(idle_motion_modifier_id_);
            idle_motion_modifier_id_ = -1;
            stackchan.removeModifier(idle_expression_modifier_id_);
            idle_expression_modifier_id_ = -1;
        }

        _is_xiaozhi_idle = true;
    } else {
        // [custom] Awake (listening/speaking): resume idle motion so the head
        // turns to look around only after the device has been woken up.
        ESP_LOGW(TAG, "Awake: resume idle motion");
        if (idle_motion_modifier_id_ < 0) {
            if (idle_motion_level_ > 0) {
                CreateIdleMotionModifier();
            }
            idle_expression_modifier_id_ = stackchan.addModifier(std::make_unique<IdleExpressionModifier>());
        }

        _is_xiaozhi_idle = false;
    }'''
    if old not in src:
        raise RuntimeError(
            f"找不到 SetStatus 里 idle motion 创建/移除代码，拒绝静默跳过 -> {target}"
        )
    src = src.replace(old, new, 1)
    open(target, "w", encoding="utf-8").write(src)
    print(f"OK: 待机转头闸门(待机pause/唤醒resume) -> {target}")


def apply_repo_patch(path, patch_path):
    # Normalize Windows patch checkouts in memory; Git still handles the
    # dependency's own checkout line-ending rules.
    with open(patch_path, "rb") as patch_file:
        patch_data = patch_file.read().replace(b"\r\n", b"\n")

    command = ["git", "-C", path, "apply"]
    check_result = subprocess.run(
        command + ["--check", "-"], input=patch_data, capture_output=True
    )
    if check_result.returncode == 0:
        subprocess.run(command + ["-"], input=patch_data, check=True)
        print(f"Applied patch {patch_path} to {path}")
        return

    reverse_result = subprocess.run(
        command + ["--reverse", "--check", "-"],
        input=patch_data,
        capture_output=True,
    )
    if reverse_result.returncode == 0:
        print(f"Patch {patch_path} is already applied to {path}")
        return

    detail = check_result.stderr.decode(errors="replace").strip()
    raise RuntimeError(
        f"Patch {patch_path} cannot be applied to {path} and is not already applied. "
        f"Resolve the dependency changes before retrying.\n{detail}"
    )


def clone_or_update_repo(
    repo_url, path, ref=None, with_submodules=False, patch_path=None
):
    if not os.path.exists(path):
        subprocess.run(["git", "clone", repo_url, path], check=True)
    else:
        subprocess.run(["git", "-C", path, "fetch"], check=True)

    if ref:
        subprocess.run(["git", "-C", path, "checkout", ref], check=True)

    if with_submodules:
        subprocess.run(
            ["git", "-C", path, "submodule", "update", "--init", "--recursive"],
            check=True,
        )

    # 应用 patch
    if patch_path:
        patch_full_path = (
            patch_path
            if os.path.isabs(patch_path)
            else os.path.join(os.getcwd(), patch_path)
        )
        apply_repo_patch(path, patch_full_path)

    # 官方 patch 应用后，把 preview_image 暴露给 LLM（对话里显示单词卡图片用）
    if os.path.basename(path.rstrip(os.sep)) == "xiaozhi-esp32":
        expose_preview_image_to_llm(path)
        fix_preview_image_jpeg_decode(path)
        set_preview_image_duration(path)
        add_audio_play_url_tool(path)



def diagnose_motion_ble(script_dir):
    """诊断 motion 遥控偶发卡死 + 修复 BLE 分片重组首片丢失不 reset。

    1) hal_ble.cpp::BleFragmentAssembler::consume():
       在 !_assembling 且 packet_index != 0 时补 reset()，避免首片丢失后
       重组器滞留在等待状态导致后续分片帧被持续丢弃。
       并在 _handle_ble_motion_write 加 1Hz 低频计数日志，确认 BLE 数据是否到达。
    2) hal_servo.cpp::ScsServo::set_angle_impl():
       加 1Hz 诊断日志，打印目标角/映射位置/舵机实际位置/扭矩/运行时行程边界，
       用于判断卡住时是否总停在同一角度或边界被收缩。

    幂等：已注入则 SKIP；找不到锚点则报错，绝不静默跳过。
    """
    ble_target = os.path.join(script_dir, "main", "hal", "hal_ble.cpp")
    servo_target = os.path.join(script_dir, "main", "hal", "hal_servo.cpp")
    if not os.path.isfile(ble_target) or not os.path.isfile(servo_target):
        raise RuntimeError(f"诊断目标文件不存在: {ble_target}, {servo_target}")

    # ---- 1. hal_ble.cpp ----
    ble = open(ble_target, encoding="utf-8").read()
    if "[MOTION-DIAG]" in ble:
        print(f"SKIP: motion BLE 诊断已注入 -> {ble_target}")
    else:
        old_reset = """        if (!_assembling) {
            if (packet_index != 0) {
                mclog::tagWarn(_tag, "unexpected fragment index {}", packet_index);
                return false;
            }
            start(total_len, total_packets);"""
        new_reset = """        if (!_assembling) {
            if (packet_index != 0) {
                mclog::tagWarn(_tag, "unexpected fragment index {}", packet_index);
                reset();
                return false;
            }
            start(total_len, total_packets);"""
        if ble.count(old_reset) != 1:
            raise RuntimeError("hal_ble.cpp 分片首片锚点不唯一或缺失")
        ble = ble.replace(old_reset, new_reset, 1)

        old_cb = """static int _handle_ble_motion_write(const char* json_data, uint16_t len, uint16_t conn_handle)
{
    std::string payload;
    uint16_t payload_len = len;
    (void)conn_handle;
    _recordIncomingWritePayload(len);
    if (!_motion_assembler.consume(json_data, len, payload, payload_len)) {
        return 0;
    }
    if (payload_len == 0) {
        return 0;
    }
    GetHAL().onBleMotionData.emit(_cachePayload(_motion_payload_cache, payload));
    return 0;
}"""
        new_cb = """static int _handle_ble_motion_write(const char* json_data, uint16_t len, uint16_t conn_handle)
{
    static uint32_t _motion_write_count = 0;
    static uint32_t _motion_emit_count = 0;
    static uint32_t _motion_diag_tick = 0;
    _motion_write_count++;
    std::string payload;
    uint16_t payload_len = len;
    (void)conn_handle;
    _recordIncomingWritePayload(len);
    if (!_motion_assembler.consume(json_data, len, payload, payload_len)) {
        return 0;
    }
    if (payload_len == 0) {
        return 0;
    }
    _motion_emit_count++;
    const uint32_t _diag_now = GetHAL().millis();
    if (_diag_now - _motion_diag_tick >= 1000) {
        _motion_diag_tick = _diag_now;
        mclog::tagInfo(_tag, "[MOTION-DIAG] writes={} emits={} last_len={}", _motion_write_count,
                       _motion_emit_count, payload_len);
    }
    GetHAL().onBleMotionData.emit(_cachePayload(_motion_payload_cache, payload));
    return 0;
}"""
        if ble.count(old_cb) != 1:
            raise RuntimeError("hal_ble.cpp motion 回调锚点不唯一或缺失")
        ble = ble.replace(old_cb, new_cb, 1)
        open(ble_target, "w", encoding="utf-8").write(ble)
        print(f"OK: motion BLE 诊断+分片 reset -> {ble_target}")

    # ---- 2. hal_servo.cpp ----
    servo = open(servo_target, encoding="utf-8").read()
    if "[SERVO-DIAG]" in servo:
        print(f"SKIP: servo 诊断已注入 -> {servo_target}")
    else:
        old_servo = """        check_mode(Mode::Position);
        _scs_bus.WritePos(_config.id, mapped_angle, 20, 0);
    }"""
        new_servo = """        check_mode(Mode::Position);
        _scs_bus.WritePos(_config.id, mapped_angle, 20, 0);

        static uint32_t _servo_diag_tick[2] = {0, 0};
        static int _servo_fail_streak[2] = {0, 0};
        const uint32_t _diag_now = GetHAL().millis();
        const int _diag_idx = _config.id == 1 ? 0 : 1;
        if (_diag_now - _servo_diag_tick[_diag_idx] >= 1000) {
            _servo_diag_tick[_diag_idx] = _diag_now;
            const int _diag_raw = _scs_bus.ReadPos(_config.id);
            const int _diag_torque = _scs_bus.ReadToqueEnable(_config.id);
            const int _diag_volt = _scs_bus.ReadVoltage(_config.id);
            if (_diag_raw < 0 || _diag_torque < 0) {
                if (++_servo_fail_streak[_diag_idx] >= 2) {
                    mclog::tagWarn(_tag,
                                   "[SERVO-RECOVER] id={} bus timeout x{}, reinit UART1 and re-enable torque",
                                   _config.id, _servo_fail_streak[_diag_idx]);
                    _scs_bus.end();
                    _scs_bus.begin(UART_NUM_1, 1000000, 6, 7);
                    _scs_bus.EnableTorque(_config.id, 1);
                    _current_mode = Mode::Position;
                    _scs_bus.WritePos(_config.id, mapped_angle, 20, 0);
                    _servo_fail_streak[_diag_idx] = 0;
                }
            } else {
                _servo_fail_streak[_diag_idx] = 0;
            }
            mclog::tagInfo(_tag,
                           "[SERVO-DIAG] id={} target_deg={} mapped={} raw={} torque={} volt={} runtimeLimit=[{},{}] angleLimit=[{},{}]",
                           _config.id, angle, mapped_angle, _diag_raw, _diag_torque, _diag_volt,
                           _runtime_raw_pos_limit.x, _runtime_raw_pos_limit.y,
                           getAngleLimit().x, getAngleLimit().y);
        }
    }"""
        if servo.count(old_servo) != 1:
            raise RuntimeError("hal_servo.cpp set_angle_impl 锚点不唯一或缺失")
        servo = servo.replace(old_servo, new_servo, 1)
        open(servo_target, "w", encoding="utf-8").write(servo)
        print(f"OK: servo 1Hz 诊断 -> {servo_target}")



def remove_yaw_angle_limit(script_dir):
    """yaw (id=1) 用于驱动脚传动，取消软件角度/位置限位。

    1) hal_servo.cpp::Hal::servo_init(): yaw angleLimit 从 [-1280,1280] 放到 [-100000,100000]，
       使 Servo::update_angle_anim_target / getCurrentAngle 不再钳位 yaw 目标角。
    2) hal_servo.cpp::ScsServo::set_angle_impl(): yaw 跳过 _runtime_raw_pos_limit 钳位。
    保留 yaw rawPosLimit=[0,1000] 作为 is_raw_pos_valid 判据，以便继续识别 raw=-1 总线读失败；
    pitch (id=2) 保持原有全部限位与堵转保护。

    幂等：已注入则 SKIP；锚点不唯一则报错，绝不静默跳过。
    """
    servo_target = os.path.join(script_dir, "main", "hal", "hal_servo.cpp")
    if not os.path.isfile(servo_target):
        raise RuntimeError(f"目标文件不存在: {servo_target}")
    servo = open(servo_target, encoding="utf-8").read()
    if "yaw 驱动脚传动: 取消软件限位" in servo:
        print(f"SKIP: yaw 无限位已注入 -> {servo_target}")
        return

    old_cfg = """    yaw_servo_config.angleLimit             = Vector2i(-1280, 1280);
    yaw_servo_config.rawPosLimit            = Vector2i(0, 1000);"""
    new_cfg = """    yaw_servo_config.angleLimit             = Vector2i(-1437, 1687);  // yaw 驱动脚传动: 取消软件限位(对应 raw 0~1000 全行程)
    yaw_servo_config.rawPosLimit            = Vector2i(0, 1000);"""
    if servo.count(old_cfg) != 1:
        raise RuntimeError("hal_servo.cpp yaw 配置锚点不唯一或缺失")
    servo = servo.replace(old_cfg, new_cfg, 1)

    old_clamp = """        int mapped_angle = _zero_pos + angle * 16 / 5 / 10;  // 一步对应 0.3125度, 0.3125 = 5/16
        mapped_angle     = uitk::clamp(mapped_angle, _runtime_raw_pos_limit.x, _runtime_raw_pos_limit.y);"""
    new_clamp = """        int mapped_angle = _zero_pos + angle * 16 / 5 / 10;  // 一步对应 0.3125度, 0.3125 = 5/16
        if (_config.id != 1) {
            mapped_angle = uitk::clamp(mapped_angle, _runtime_raw_pos_limit.x, _runtime_raw_pos_limit.y);
        }"""
    if servo.count(old_clamp) != 1:
        raise RuntimeError("hal_servo.cpp set_angle_impl 钳位锚点不唯一或缺失")
    servo = servo.replace(old_clamp, new_clamp, 1)

    open(servo_target, "w", encoding="utf-8").write(servo)
    print(f"OK: yaw 无限位 -> {servo_target}")



def soften_servo_write_pos(script_dir):
    """抑制舵机峰值电流：set_angle_impl 的 WritePos 从 (20ms, 不限速) 改为 (100ms, 限速300)。

    现场证据：动作高位大电流瞬间两只舵机同时 raw/torque/volt=-1（静态 volt=51 偏低），
    既非 BLE 也非固件逻辑。每 20ms 下发一次目标且要求 20ms 到位会持续拉出峰值电流，
    放宽到位时间并限速可削平电流尖峰，降低供电瞬跌导致的舵机总线失联概率。

    幂等：已注入则 SKIP；锚点不唯一则报错，绝不静默跳过。
    """
    servo_target = os.path.join(script_dir, "main", "hal", "hal_servo.cpp")
    if not os.path.isfile(servo_target):
        raise RuntimeError(f"目标文件不存在: {servo_target}")
    servo = open(servo_target, encoding="utf-8").read()
    if "yaw 驱动脚传动: 抑制峰值电流" in servo:
        print(f"SKIP: 舵机限速已注入 -> {servo_target}")
        return

    old = """        check_mode(Mode::Position);
        _scs_bus.WritePos(_config.id, mapped_angle, 20, 0);

        static uint32_t _servo_diag_tick[2] = {0, 0};"""
    new = """        check_mode(Mode::Position);
        // yaw 驱动脚传动: 抑制峰值电流(100ms 到位 + 限速 300)
        _scs_bus.WritePos(_config.id, mapped_angle, 100, 300);

        static uint32_t _servo_diag_tick[2] = {0, 0};"""
    if servo.count(old) != 1:
        raise RuntimeError("hal_servo.cpp set_angle_impl WritePos 锚点不唯一或缺失")
    servo = servo.replace(old, new, 1)
    open(servo_target, "w", encoding="utf-8").write(servo)
    print(f"OK: 舵机限速抑制峰值电流 -> {servo_target}")


def fetch_dependencies():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(script_dir, "repos.json")

    with open(config_path) as f:
        repos = json.load(f)

    for repo in repos:
        repo_path = os.path.join(script_dir, repo["path"])
        branch = repo.get("branch")
        with_submodules = repo.get("with_submodules", False)
        patch = repo.get("patch")
        if patch and not os.path.isabs(patch):
            patch = os.path.join(script_dir, patch)
        clone_or_update_repo(repo["url"], repo_path, branch, with_submodules, patch)

    # 待机转头闸门：改 fork 仓库自己的 stackchan_display.cc（不在子模块里）
    gate_idle_motion_on_awake_state(script_dir)
    diagnose_motion_ble(script_dir)
    remove_yaw_angle_limit(script_dir)
    soften_servo_write_pos(script_dir)


if __name__ == "__main__":
    fetch_dependencies()
