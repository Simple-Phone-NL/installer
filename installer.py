import subprocess
import sys
import os
import time
from getpass import getpass

from core import parts

def ask_login():
    """Ask for a login until the server accepts one, then store it."""
    if parts.login_from_env() is not None:
        print(f"Note: {parts.ENV_USER} and {parts.ENV_PASS} are set and are used "
              "first next time. Correct or remove them.")
    while True:
        user = input("Username (leave empty to stop): ").strip()
        if not user:
            print("No login entered, exiting.")
            sys.exit(1)
        login = parts.Login(user, getpass("Password (not shown): "))
        try:
            parts.check_login(login)
        except parts.LoginRejected as e:
            print(e)
            continue
        if not parts.save_login(login):
            print("The login could not be stored, you will be asked again next time.")
        return login

def download_file(filename, url, login):
    print(f"Downloading {filename}...")

    def show_progress(done, total):
        if total > 0:
            print(f"\r{done * 100 // total}% downloaded", end="")

    try:
        parts.download_file(url, os.path.join(DOWNLOAD_DIR, filename), login, show_progress)
    except parts.LoginRejected:
        raise
    except parts.DownloadError as e:
        raise parts.DownloadError(f"{filename}: {e}") from None
    print(f"\nFinished downloading {filename}")

def update_files():
    try:
        login = parts.find_login()
        if login is None:
            try:
                parts.check_login(None)
            except parts.LoginRejected as e:
                print(e)
                login = ask_login()
        while True:
            try:
                for filename, url in files.items():
                    download_file(filename, url, login)
                return
            except parts.LoginRejected as e:
                print(e)
                login = ask_login()
    except parts.DownloadError as e:
        print(f"\nDownload failed. {e}")
        print("Nothing was flashed.")
        sys.exit(1)

def report_updates():
    """Tell the user about new files; never stops the program."""
    print("Checking for new files...")
    try:
        new, problems = parts.check_for_updates(DOWNLOAD_DIR, parts.find_login())
    except parts.DownloadError as e:
        print(f"Could not check for new files. {e}\n")
        return
    for problem in problems:
        print(f"Could not check {problem}")
    if new:
        print(f"NEW FILES AVAILABLE: {', '.join(new)}. Choose option 1 to download them.\n")
    elif not problems:
        print("Your files are up to date.\n")


def run(cmd):
    print(f"\n> {cmd}")
    result = subprocess.run(cmd, shell=True)
    if result.returncode != 0:
        print("Command failed!")
        sys.exit(1)

def check_adb():
    print("Checking for connected device...")
    try:
        result = subprocess.check_output(f"{ADB} devices", shell=True).decode()
    except subprocess.CalledProcessError as e:
        raise RuntimeError("command '{}' return with error (code {}): {}".format(e.cmd, e.returncode, e.output))
    lines = result.strip().split("\n")[1:]
    devices = [l for l in lines if "device" in l]

    if not devices:
        print("No device detected.")
        sys.exit(1)

    print("Device detected:", devices[0])

def reboot_bootloader():
    run(f"{ADB} reboot bootloader")

def check_fastboot():
    result = subprocess.check_output(f"{FASTBOOT} devices", shell=True).decode()

    if not result.strip():
        print("No fastboot device detected.")
        sys.exit(1)

    print("Fastboot device detected.")

def flash_recovery():
    try:
        run(f"{FASTBOOT} flash recovery {DOWNLOADS}/recovery.img")
        run(f"{FASTBOOT} flash splash {DOWNLOADS}/splash.img")
    except:
        sys.exit(1)

def sideload_software():
    try:
        run(f"{ADB} -d sideload {DOWNLOADS}/software.zip")
    except:
        sys.exit(1)
files = parts.part_files()

ADB = os.path.join("apt", "adb")
FASTBOOT = os.path.join("apt", "fastboot")
DOWNLOAD_DIR = "downloads"
DOWNLOADS = os.path.join("downloads")

report_updates()
choice = input("Please choose from one of the following options: \n1 Update Files before starting (enter 1) \n2 Start from the beginning (enter 2) \n3 My device is already in fastboot (enter 3) \n4 My device is already in recovery (enter 4)\nYour choice: ")

if choice == "1":
    update_files()
    check_adb()
    reboot_bootloader()
elif choice == "2":
    check_adb()
    reboot_bootloader()
elif choice == "4":
    sideload_software()
    sys.exit(1)
else:
    print("Invalid choice, exiting.")
    sys.exit(1)
print("Waiting for the device to boot into fastboot")
if(input("Please press enter when the device screen is on but black")): 
    print("Running fastboot commands now")
check_fastboot()
flash_recovery()

enter = input("Please now hold the volume up button (the one far away from the power button) and the power button. Immediatly let go when the boot logo appears, press enter when you are done with this process")
print("Flashing complete! The device should now boot into a pink recovery screen")
enter = input("Please Factory Reset the device. Then select Apply Update -> Apply from ADB. Press enter when you are done with this process")
sideload_software()
print("Complete! Please now select Reboot System Now")