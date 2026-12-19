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


if __name__ == "__main__":
    fetch_dependencies()
