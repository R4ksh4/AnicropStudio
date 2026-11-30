# -*- coding: utf-8 -*-
"""
win_integration.py - Anicrop Studio Windows 系统集成与默认看图注册器
特性:
  1. 零管理员权限 (纯 HKCU 操作)，无 UAC 弹窗骚扰；
  2. 微软官方标准 Capabilities 注册，完美出现在 Windows 10/11 默认应用与打开方式列表；
  3. 文件夹右键「在 Anicrop Studio 中打开」+ 文件夹空白处右键；
  4. 开始菜单快捷方式 (Win+S 秒搜到)；
  5. 一键注册 / 一键卸载，干净零残留。
"""

import os
import subprocess
import sys
import winreg
from pathlib import Path

SUPPORTED_EXTS = [
    ".jpg", ".jpeg", ".png", ".webp", ".bmp",
    ".cr3", ".cr2", ".arw", ".nef", ".dng", ".rw2"
]

APP_PROGID = "AnicropStudio.Image"
APP_NAME = "Anicrop Studio"
APP_DESC = "Anicrop Studio - 二次元漫展返图流极客工作台"


def _get_app_cmd_and_icon() -> tuple[str, str, str]:
    """返回 (文件启动命令, 文件夹启动命令, 图标路径)"""
    base_dir = Path(__file__).resolve().parent
    icon_path = base_dir / "assets" / "anicrop.ico"
    if not icon_path.exists():
        icon_path = base_dir / "anicrop.ico"

    if getattr(sys, "frozen", False):
        exe_path = os.path.abspath(sys.executable)
        file_cmd = f'"{exe_path}" "%1"'
        dir_cmd = f'"{exe_path}" "%V"'
        icon_str = str(icon_path) if icon_path.exists() else f'"{exe_path}",0'
    else:
        python_exe = sys.executable
        pythonw = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
        runner = pythonw if os.path.exists(pythonw) else python_exe
        main_script = os.path.abspath(sys.argv[0])
        file_cmd = f'"{runner}" "{main_script}" "%1"'
        dir_cmd = f'"{runner}" "{main_script}" "%V"'
        icon_str = str(icon_path) if icon_path.exists() else f'"{python_exe}",0'

    return file_cmd, dir_cmd, icon_str


def _set_reg_sz(root, subkey: str, name: str | None, value: str):
    with winreg.CreateKey(root, subkey) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _delete_reg_key_tree(root, subkey: str):
    try:
        with winreg.OpenKey(root, subkey) as k:
            while True:
                try:
                    sub = winreg.EnumKey(k, 0)
                    _delete_reg_key_tree(root, f"{subkey}\\{sub}")
                except OSError:
                    break
        winreg.DeleteKey(root, subkey)
    except OSError:
        pass


def is_system_integrated() -> bool:
    """检查是否已经向 HKCU 注册了应用程序与打开方式"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\Applications\AnicropStudio.exe\shell\open\command"):
            return True
    except OSError:
        return False


def register_system_integration() -> bool:
    """一键向 Windows 注册右键菜单、开始菜单搜索与默认应用候选资格"""
    file_cmd, dir_cmd, icon_str = _get_app_cmd_and_icon()
    hkcu = winreg.HKEY_CURRENT_USER

    try:
        # 1. 注册核心 ProgID (文件类型处理器)
        _set_reg_sz(hkcu, f"Software\\Classes\\{APP_PROGID}", None, "照片 / RAW 生肉 (Anicrop Studio)")
        _set_reg_sz(hkcu, f"Software\\Classes\\{APP_PROGID}\\DefaultIcon", None, icon_str)
        _set_reg_sz(hkcu, f"Software\\Classes\\{APP_PROGID}\\shell\\open", "FriendlyAppName", APP_NAME)
        _set_reg_sz(hkcu, f"Software\\Classes\\{APP_PROGID}\\shell\\open\\command", None, file_cmd)

        # 2. 注册 Applications\AnicropStudio.exe
        app_key = r"Software\Classes\Applications\AnicropStudio.exe"
        _set_reg_sz(hkcu, app_key, "FriendlyAppName", APP_NAME)
        _set_reg_sz(hkcu, f"{app_key}\\DefaultIcon", None, icon_str)
        _set_reg_sz(hkcu, f"{app_key}\\shell\\open\\command", None, file_cmd)
        for ext in SUPPORTED_EXTS:
            _set_reg_sz(hkcu, f"{app_key}\\SupportedTypes", ext, "")

        # 3. 注入各格式的 OpenWithList / OpenWithProgids
        for ext in SUPPORTED_EXTS:
            _set_reg_sz(hkcu, f"Software\\Classes\\{ext}\\OpenWithProgids", APP_PROGID, "")
            _set_reg_sz(hkcu, f"Software\\Classes\\{ext}\\OpenWithList\\AnicropStudio.exe", None, "")

        # 4. 注册微软官方标准 Capabilities (进入系统“默认应用”列表的核心机制)
        cap_key = r"Software\AnicropStudio\Capabilities"
        _set_reg_sz(hkcu, cap_key, "ApplicationName", APP_NAME)
        _set_reg_sz(hkcu, cap_key, "ApplicationDescription", APP_DESC)
        _set_reg_sz(hkcu, cap_key, "ApplicationIcon", icon_str)
        for ext in SUPPORTED_EXTS:
            _set_reg_sz(hkcu, f"{cap_key}\\FileAssociations", ext, APP_PROGID)

        _set_reg_sz(hkcu, r"Software\RegisteredApplications", "AnicropStudio", cap_key)

        # 5. 文件夹右键菜单: 「📸 在 Anicrop Studio 中打开」
        menu_title = "📸 在 Anicrop Studio 中打开"
        for target in ("Directory", "Directory\\Background"):
            sub_key = f"Software\\Classes\\{target}\\shell\\AnicropStudio"
            _set_reg_sz(hkcu, sub_key, None, menu_title)
            _set_reg_sz(hkcu, sub_key, "Icon", icon_str)
            _set_reg_sz(hkcu, f"{sub_key}\\command", None, dir_cmd)

        # 6. 生成开始菜单快捷方式 (Win + S 搜索即出)
        create_start_menu_shortcut()
        return True
    except Exception as e:
        print(f"❌ 注册系统集成失败: {e}")
        return False


def unregister_system_integration() -> bool:
    """彻底清理所有注入的 HKCU 注册表键值与开始菜单快捷方式，零残留"""
    hkcu = winreg.HKEY_CURRENT_USER

    try:
        _delete_reg_key_tree(hkcu, f"Software\\Classes\\{APP_PROGID}")
        _delete_reg_key_tree(hkcu, r"Software\Classes\Applications\AnicropStudio.exe")
        _delete_reg_key_tree(hkcu, r"Software\Classes\Directory\shell\AnicropStudio")
        _delete_reg_key_tree(hkcu, r"Software\Classes\Directory\Background\shell\AnicropStudio")
        _delete_reg_key_tree(hkcu, r"Software\AnicropStudio")

        try:
            with winreg.OpenKey(hkcu, r"Software\RegisteredApplications", 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, "AnicropStudio")
        except OSError:
            pass

        for ext in SUPPORTED_EXTS:
            try:
                with winreg.OpenKey(hkcu, f"Software\\Classes\\{ext}\\OpenWithProgids", 0, winreg.KEY_SET_VALUE) as k:
                    winreg.DeleteValue(k, APP_PROGID)
            except OSError:
                pass
            _delete_reg_key_tree(hkcu, f"Software\\Classes\\{ext}\\OpenWithList\\AnicropStudio.exe")

        # 删除快捷方式
        lnk = get_start_menu_shortcut_path()
        if lnk.exists():
            try:
                lnk.unlink()
            except OSError:
                pass

        return True
    except Exception as e:
        print(f"❌ 清理系统集成失败: {e}")
        return False


def get_start_menu_shortcut_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / r"Microsoft\Windows\Start Menu\Programs\Anicrop Studio.lnk"


def create_start_menu_shortcut() -> bool:
    """纯 Windows PowerShell 调用 WScript.Shell 生成开始菜单快捷方式 (零依赖)"""
    lnk_path = get_start_menu_shortcut_path()
    try:
        lnk_path.parent.mkdir(parents=True, exist_ok=True)
        _, _, icon_str = _get_app_cmd_and_icon()
        clean_icon = icon_str.split(",")[0].strip('"')

        if getattr(sys, "frozen", False):
            target_exe = os.path.abspath(sys.executable)
            args_str = ""
            work_dir = str(Path(target_exe).parent)
        else:
            python_exe = sys.executable
            pythonw = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
            target_exe = pythonw if os.path.exists(pythonw) else python_exe
            args_str = f'"{os.path.abspath(sys.argv[0])}"'
            work_dir = str(Path(__file__).resolve().parent)

        ps_script = (
            f"$ws = New-Object -ComObject WScript.Shell; "
            f"$s = $ws.CreateShortcut('{str(lnk_path)}'); "
            f"$s.TargetPath = '{target_exe}'; "
            f"$s.Arguments = '{args_str}'; "
            f"$s.WorkingDirectory = '{work_dir}'; "
            f"$s.IconLocation = '{clean_icon}'; "
            f"$s.Description = '{APP_DESC}'; "
            f"$s.Save()"
        )

        si = None
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            startupinfo=si,
            timeout=5,
            check=True
        )
        return True
    except Exception as e:
        print(f"⚠️ 生成开始菜单快捷方式异常: {e}")
        return False


def open_windows_default_apps_settings():
    """直接调出 Windows 10/11 的默认应用设置界面"""
    try:
        os.startfile("ms-settings:defaultapps")
    except Exception:
        try:
            subprocess.Popen(["control", "/name", "Microsoft.DefaultPrograms"])
        except Exception:
            pass