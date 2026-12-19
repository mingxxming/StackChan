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
