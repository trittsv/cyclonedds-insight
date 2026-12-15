"""
 * Copyright(c) 2024 Sven Trittler
 *
 * This program and the accompanying materials are made available under the
 * terms of the Eclipse Public License v. 2.0 which is available at
 * http://www.eclipse.org/legal/epl-2.0, or the Eclipse Distribution License
 * v. 1.0 which is available at
 * http://www.eclipse.org/org/documents/edl-v10.php.
 *
 * SPDX-License-Identifier: EPL-2.0 OR BSD-3-Clause
"""

from PySide6.QtCore import QThread, Signal, Slot, QObject, QTemporaryDir
from utils.platform_utils import IS_MOBILE

if not IS_MOBILE:
    from PySide6.QtCore import QProcess
from PySide6.QtCore import QUrl, QSettings
from PySide6.QtNetwork import (
    QNetworkProxy, QNetworkAccessManager, QNetworkRequest, QNetworkReply
)
from PySide6.QtWidgets import QApplication
from loguru import logger as logging
import requests
import os
import re
import sys
from threading import Lock
import hashlib
import shutil
import subprocess
import tarfile
import tempfile
import json
import urllib.parse
import platform


# Updates come from GitHub Releases of this repository (overridable per build
# through build_info.CYCLONEDDS_INSIGHT_UPDATE_REPOSITORY, e.g. for forks).
# - Tag builds (refs/tags/<version>) follow the release channel: the latest
#   published, non-prerelease release.
# - All other builds follow the nightly channel: the rolling "nightly"
#   prerelease, which .github/workflows/build.yml refreshes on every master
#   build. Its body carries "build-id:", "version:" and "commit:" lines.
DEFAULT_UPDATE_REPOSITORY = "eclipse-cyclonedds/cyclonedds-insight"
GITHUB_API = "https://api.github.com"
NIGHTLY_TAG = "nightly"
MASTER_BRANCH = "refs/heads/master"
RELEASE_CHANNEL = "release"
NIGHTLY_CHANNEL = "nightly"
USER_AGENT = b"CycloneDDS-Insight-Updater"


def select_channel(currentBranch: str) -> str:
    if currentBranch.startswith("refs/tags/"):
        return RELEASE_CHANNEL
    return NIGHTLY_CHANNEL


def release_url(repository: str, channel: str) -> str:
    if channel == RELEASE_CHANNEL:
        return f"{GITHUB_API}/repos/{repository}/releases/latest"
    return f"{GITHUB_API}/repos/{repository}/releases/tags/{NIGHTLY_TAG}"


def release_by_tag_url(repository: str, tag: str) -> str:
    return f"{GITHUB_API}/repos/{repository}/releases/tags/{urllib.parse.quote(tag)}"


def parse_version(text: str):
    """Returns the version as a tuple of ints, or None if it is not x.y.z-like."""
    text = (text or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    if not re.fullmatch(r"\d+(\.\d+)*", text):
        return None
    parts = [int(part) for part in text.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer_version(candidate: str, current: str) -> bool:
    candidateVersion = parse_version(candidate)
    currentVersion = parse_version(current)
    if candidateVersion is None:
        return False
    if currentVersion is None:
        return True
    return candidateVersion > currentVersion


def parse_release_metadata(body: str) -> dict:
    """Reads the "key: value" lines that the nightly release body carries."""
    metadata = {}
    for line in (body or "").splitlines():
        match = re.fullmatch(r"\s*([a-z][a-z-]*):\s*(\S+)\s*", line)
        if match and match.group(1) not in metadata:
            metadata[match.group(1)] = match.group(2)
    return metadata


def _to_int(value) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def release_version(release: dict) -> str:
    """The version the release's asset names carry."""
    if release.get("tag_name") == NIGHTLY_TAG:
        version = parse_release_metadata(release.get("body", "")).get("version", "")
    else:
        version = release.get("tag_name", "")
    if parse_version(version) is None:
        raise ValueError(f"Release {release.get('tag_name')} has no valid version: {version!r}")
    return version.lstrip("vV")


def evaluate_update(channel: str, release: dict, currentVersion: str,
                    currentBuildId: str, currentBranch: str) -> str:
    """Returns the release tag to update to, or "" when up to date."""
    if release.get("draft"):
        return ""
    tag = release.get("tag_name", "")
    if channel == RELEASE_CHANNEL:
        if release.get("prerelease"):
            return ""
        return tag if is_newer_version(tag, currentVersion) else ""

    metadata = parse_release_metadata(release.get("body", ""))
    if "build-id" not in metadata:
        raise ValueError("Nightly release has no build-id")
    latestBuildId = _to_int(metadata["build-id"])
    # Azure DevOps build ids are far smaller than GitHub run ids, so builds
    # from the old pipeline always see the first GitHub nightly as newer.
    if latestBuildId > _to_int(currentBuildId) or currentBranch != MASTER_BRANCH:
        return tag
    return ""


def normalize_arch(machine: str) -> str:
    """Maps platform.machine() spellings to the asset suffixes (x64, arm64)."""
    arch = machine.lower()
    if arch in ("amd64", "x86_64"):
        return "x64"
    if arch in ("aarch64", "arm64"):
        return "arm64"
    return arch


def macos_hardware_arch() -> str:
    """The Mac's CPU architecture, also when this process is x64 under Rosetta.

    platform.machine() reports the architecture of the running process, so an
    x64 build on Apple silicon sees "x86_64" and would never move to the native
    build. hw.optional.arm64 is 1 on Apple silicon and missing on Intel Macs.
    """
    try:
        result = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.optional.arm64"],
                                capture_output=True, text=True, timeout=5)
        if result.returncode == 0 and result.stdout.strip() == "1":
            return "arm64"
    except Exception as e:
        logging.warning(f"Could not query the CPU architecture: {e}")
    return normalize_arch(platform.machine())


def platform_asset_names(version: str, sysPlatform: str = None, machine: str = None) -> list:
    """The update packages for this machine, most preferred first.

    On macOS, machine is the hardware architecture (see macos_hardware_arch).
    Apple silicon prefers the native arm64 bundle and falls back to the x64
    bundle, which runs through Rosetta, for releases built without arm64.
    """
    sysPlatform = sys.platform if sysPlatform is None else sysPlatform
    if sysPlatform == "darwin":
        arch = normalize_arch(machine) if machine is not None else macos_hardware_arch()
        if arch == "arm64":
            return [f"cyclonedds-insight-{version}-macos-arm64.tar.gz",
                    f"cyclonedds-insight-{version}-macos-x64.tar.gz"]
        if arch == "x64":
            return [f"cyclonedds-insight-{version}-macos-x64.tar.gz"]
        raise ValueError(f"Unknown platform: {sysPlatform} {arch}")
    arch = normalize_arch(platform.machine() if machine is None else machine)
    if sysPlatform.startswith("linux"):
        return [f"cyclonedds-insight-{version}-linux-{arch}.tar.gz"]
    if sysPlatform.startswith("win"):
        return [f"cyclonedds-insight-{version}-windows-{arch}.exe"]
    raise ValueError(f"Unknown platform: {sysPlatform} {arch}")


def find_asset(release: dict, assetName: str):
    for asset in release.get("assets", []):
        if asset.get("name") == assetName:
            return asset
    return None


def select_asset(release: dict, assetNames: list):
    """The first of assetNames the release has, or None."""
    for name in assetNames:
        asset = find_asset(release, name)
        if asset is not None:
            return asset
    return None


def replace_macos_app(packagePath: str, appPath: str):
    """Swaps the bundle at appPath for the one in the package.

    The bundle is replaced as a whole instead of extracted over the old one, so
    files of a previous build, e.g. of the other architecture, do not linger.
    The new bundle takes appPath's name, also when the user renamed the app.
    """
    parent = os.path.dirname(appPath)
    # Staged next to the app, on the same volume, so that renames are atomic.
    staging = tempfile.mkdtemp(prefix=".cyclonedds-insight-update-", dir=parent)
    try:
        with tarfile.open(packagePath, "r:gz") as tar:
            tar.extractall(staging)
        newApp = os.path.join(staging, "CycloneDDS Insight.app")
        if not os.path.isdir(newApp):
            raise ValueError("The update package contains no CycloneDDS Insight.app")
        previous = os.path.join(staging, "previous.app")
        os.rename(appPath, previous)
        try:
            os.rename(newApp, appPath)
        except Exception:
            os.rename(previous, appPath)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def verify_digest(filePath: str, digest: str):
    """Checks a GitHub asset digest ("sha256:<hex>"); other or no digests are skipped."""
    if not digest or not digest.startswith("sha256:"):
        logging.info("No sha256 digest published for the asset, skipping verification")
        return
    expected = digest.split(":", 1)[1].lower()
    sha = hashlib.sha256()
    with open(filePath, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)
    if sha.hexdigest() != expected:
        raise ValueError("Downloaded update does not match its published checksum")
    logging.info("Checksum of the downloaded update verified")


class WorkerThread(QThread):

    downloadedBytes = Signal(int)
    message = Signal(str)
    installCompleted = Signal()
    error = Signal(str)
    proxyAuthRequired = Signal()

    def __init__(self, parent=None):
        super().__init__()
        self.running = False
        self.mutex = Lock()
        self.success = False
        self.settings = QSettings()
        self.proxyUsername = ""
        self.proxyPassword = ""

    @Slot(str, str)
    def setProxyCredentials(self, username: str, password: str):
        logging.info(f"Worker: Set proxy credentials")
        self.proxyUsername = username
        self.proxyPassword = password

    def run(self):
        self.running = True
        self.downloadFile(self.organization, self.project, self.buildId)
        logging.trace("WorkerThread stopped")

    def _download_file(self, url, local_filename):
        logging.info(f"Downloading file from {url} to {local_filename}")
        proxy = self.setupProxy()
        if proxy:
            logging.info(f"Using proxy for download file")
        else:
            logging.info("No proxy for download file")

        with requests.get(url, proxies=proxy ,stream=True) as r:
            r.raise_for_status()
            with open(local_filename, 'wb') as f:
                total_bytes = 0
                for chunk in r.iter_content(chunk_size=8192):
                    if not self.running:
                        raise ValueError("Download canceled by user")
                    if chunk:
                        f.write(chunk)
                        total_bytes += len(chunk)
                        self.downloadedBytes.emit(total_bytes)
        return local_filename

    @Slot(str, str, str)
    def setDownloadInfo(self, organization, project, buildId, appDir):
        self.organization = organization
        self.project = project
        self.buildId = buildId
        self.appDir = appDir

    @Slot()
    def stop(self):
        self.running = False

    def setupProxy(self):
        enabled = self.settings.value("proxy/enabled", False, type=bool)
        if enabled:
            host = self.settings.value("proxy/host", "", type=str)
            port = self.settings.value("proxy/port", 8080, type=int)
            logging.info(f"Set proxy: {host}:{port}")
            proxy = {
                "http": f"http://{host}:{port}",
                "https": f"http://{host}:{port}",
            }
            username = urllib.parse.quote(self.proxyUsername)
            password = urllib.parse.quote(self.proxyPassword)
            if username != "" and password != "":
                logging.info("Using proxy with credentials.")
                proxy["http"] = f"http://{username}:{password}@{host}:{port}"
                proxy["https"] = f"http://{username}:{password}@{host}:{port}"
            else:
                logging.info("No Credentials provided.")
            return proxy
        return None

    @Slot(str, str, str)
    def downloadFile(self, organization, project, buildId):
        """Downloads and installs a GitHub release.

        organization/project are the GitHub owner/repository and buildId is
        the release tag ("nightly" or a version). The names stay as they were
        for the Azure DevOps updater, because QML and the Linux Updater
        command line (--organization/--project/--buildId) use them.
        """
        try:
            proxy = self.setupProxy()
            if proxy:
                logging.info(f"Using proxy for download")
            else:
                logging.info("No proxy for download")

            url = release_by_tag_url(f"{organization}/{project}", buildId)
            logging.info(f"Fetching release: {url}")
            response = None
            try:
                response = requests.get(url, proxies=proxy, timeout=30, headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": USER_AGENT.decode(),
                })
            except Exception as e:
                errorMsg = str(e)
                if "407" in errorMsg:
                    logging.info("Proxy Auth needed.")
                    self.proxyAuthRequired.emit()
                raise ValueError(errorMsg)

            response.raise_for_status()
            release = response.json()
            logging.debug(f"Release response: {release}")

            self.installCompleted.emit()

            version = release_version(release)
            assetNames = platform_asset_names(version)
            asset = select_asset(release, assetNames)
            if asset is None:
                raise ValueError(f"No update package {' or '.join(assetNames)} in release {buildId}")
            assetName = asset["name"]

            logging.info(f"Downloading {assetName} from release {buildId} ...")
            temp_dir = QTemporaryDir()
            temp_dir.setAutoRemove(False)
            if temp_dir.isValid():
                path = temp_dir.path()
                logging.debug(f"Temporary folder created at: {path}")
            else:
                raise SystemError("Failed to create temporary folder")
            package_path = os.path.join(path, assetName)
            self._download_file(asset["browser_download_url"], package_path)

            self.installCompleted.emit()
            self.message.emit("Verifying ...")
            verify_digest(package_path, asset.get("digest", ""))

            appPath = self.appDir
            if self.appDir == "":
                appPath = sys._MEIPASS
            if appPath.endswith("/Contents/Frameworks"):
                appPath = appPath[:appPath.rfind("/Contents/Frameworks")]

            logging.debug(f"appPath={appPath}")
            artifact_dir = os.path.dirname(appPath)
            logging.debug(f"Artifact directory: {artifact_dir}")

            self.installCompleted.emit()
            self.message.emit("Installing ...")

            # Install the application
            process = QProcess()
            if sys.platform == "darwin":
                replace_macos_app(package_path, appPath)
                logging.info(f"Replaced {appPath} with {assetName}")
                process.setProgram("sh")
                process.setArguments(["-c", f"sleep 2 && open \"{appPath}\""])
            elif sys.platform.startswith("linux"):
                tempUnarchivedFolder = QTemporaryDir()
                logging.info(f"Extract {package_path} to {tempUnarchivedFolder.path()}")
                with tarfile.open(package_path, "r:gz") as tar:
                    tar.extractall(tempUnarchivedFolder.path())
                logging.info(f"Copy files to {artifact_dir}")
                shutil.copytree(tempUnarchivedFolder.path(), artifact_dir, dirs_exist_ok=True)
                logging.info(f"Copy done")
                appPath = f"{appPath}{os.sep}CycloneDDS Insight"
                process.setProgram(appPath)
            elif sys.platform.startswith("win"):
                # Windows installer install and launch the application on the same call
                process.setProgram(package_path)
                process.setArguments(["/SP-", "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/FORCECLOSEAPPLICATIONS", "/NOCANCEL"])

            # Launch the application
            self.installCompleted.emit()
            self.message.emit("Launch ...")
            logging.info(f"Launching the new application instance...")
            success = process.startDetached()
            if not success:
                logging.error("Failed to launch the new application instance.")
                raise ValueError("Failed to launch the new application instance.")

            logging.info("Update success")
            self.success = True

        except Exception as e:
            self.error.emit(str(e))
            logging.error(f"Error: {e}")


class UpdaterModel(QObject):

    updateStepCompleted = Signal(str)
    completed = Signal()
    error = Signal(str)

    proxyAuthRequired = Signal()
    proxyAuthRequiredUpdater = Signal()

    newBuildFound = Signal(str)
    newBuildError = Signal()

    workerSetProxyCredentialsSignal = Signal(str, str)

    def __init__(self, pipelineId, buildId, currentBranch, parent=None,
                 currentVersion=None, repository=None):
        super().__init__(parent)
        self.worker = None
        self.proxyUsername = ""
        self.proxyPassword = ""
        self.settings = QSettings()
        self.proxy = QNetworkProxy()
        self.manager = QNetworkAccessManager()

        if currentVersion is None:
            from version import CYCLONEDDS_INSIGHT_VERSION
            currentVersion = CYCLONEDDS_INSIGHT_VERSION
        if repository is None:
            from utils import build_info_helper
            repository = build_info_helper.getUpdateRepository()
        if repository.count("/") != 1:
            logging.warning(f"Invalid update repository {repository!r}, using {DEFAULT_UPDATE_REPOSITORY}")
            repository = DEFAULT_UPDATE_REPOSITORY

        # pipelineId identified the Azure DevOps pipeline and is unused since
        # updates come from GitHub Releases; it stays for the callers.
        self.pipelineId = pipelineId
        self.currentBuildId = buildId
        self.currentBranch = currentBranch
        self.currentVersion = currentVersion
        self.repositoryOwner, self.repositoryName = repository.split("/")
        self.channel = select_channel(currentBranch)
        self.latestBuildUrl = QUrl(release_url(repository, self.channel))

    @Slot(result=str)
    def getRepositoryOwner(self) -> str:
        return self.repositoryOwner

    @Slot(result=str)
    def getRepositoryName(self) -> str:
        return self.repositoryName

    def requiresRoot(self, appDir):
        return not os.access(appDir, os.R_OK | os.W_OK)

    @Slot(str, str, str, str)
    def downloadFile(self, organization, project, buildId, appDir):
        if IS_MOBILE:
            self.error.emit("Install an updated app package to update Insight on mobile devices.")
            return

        if sys.platform == "darwin" or appDir != "" or sys.platform.startswith("win"):
            # MacOS and Windows (via installer) can run directly

            logging.info("Running update ...")
            self.updateStepCompleted.emit("Downloading...")
            self.worker = WorkerThread()
            self.worker.downloadedBytes.connect(self.onDownloadedBytes)
            self.worker.installCompleted.connect(self.installCompleted)
            self.worker.proxyAuthRequired.connect(self.workerProxyRequestSlot)
            self.workerSetProxyCredentialsSignal.connect(self.worker.setProxyCredentials)
            self.worker.error.connect(self.installError)
            self.worker.message.connect(self.installMessage)
            self.worker.setDownloadInfo(organization, project, buildId, appDir)
            self.worker.setProxyCredentials(self.proxyUsername, self.proxyPassword)
            self.worker.start()
            self.worker.finished.connect(self.onWorkerFinished)

        else:
            # Only on linux needed
            logging.info(f"Running Updater exe ...")

            tempdir = QTemporaryDir()
            tempdir.setAutoRemove(False)

            appPath = sys._MEIPASS
            logging.debug(f"appPath raw: {appPath}")
            if appPath.endswith(f"{os.sep}_internal"):
                appPath = appPath[:appPath.rfind(f"{os.sep}_internal")]
            appDir = appPath

            # Copy a file to cxyz
            updaterExe = "Updater.exe" if sys.platform.startswith("win") else "Updater"
            updaterFilePath = os.path.join(appDir, updaterExe)
            updaterFilePathDest = os.path.join(tempdir.path(), updaterExe)
            logging.info(f"Copied {updaterFilePath} to {updaterFilePathDest}")
            shutil.copy2(updaterFilePath, updaterFilePathDest)

            logging.debug(f"appDir: {appDir}")

            if self.requiresRoot(appDir):
                errMsg = f"Requires root: {appDir}"
                logging.error(errMsg)
                self.installError(errMsg)
                return

            process: QProcess = QProcess()
            process.setWorkingDirectory(tempdir.path())
            process.setProgram(f".{os.sep}Updater")
            process.setArguments(["--appDir", appDir, "--organization", organization, "--project", project, "--buildId", buildId])
            success = process.startDetached()
            if success:
                QApplication.quit()
            else:
                logging.error("Failed to launch the Updater executable.")

    @Slot()
    def onWorkerFinished(self):
        logging.debug("Worker thread finished")
        if self.worker:
            if self.worker.success:
                logging.info("Exiting the current application instance after successful update...")
                QApplication.quit()

    @Slot(int)
    def onDownloadedBytes(self, bytes: int):
        mb = bytes / (1024 * 1024)
        self.updateStepCompleted.emit(f"Downloading... ({mb:.0f} MB)")

    @Slot()
    def cancel(self):
        self.updateStepCompleted.emit("Cancelling...")
        if self.worker:
            self.worker.stop()
            self.worker.wait()

    @Slot(str)
    def installMessage(self, message: str):
        self.updateStepCompleted.emit(message)

    @Slot()
    def installCompleted(self):
        self.completed.emit()

    @Slot(str)
    def installError(self, error: str):
        self.error.emit(f"Error: {error}")

    @Slot()
    def workerProxyRequestSlot(self):
        logging.info("Update worker needs auth.")
        self.proxyAuthRequiredUpdater.emit()

    @Slot(str, str)
    def setProxyCredentials(self, username: str, password: str):
        logging.info("Set proxy credentials")
        self.proxyUsername = username
        self.proxyPassword = password
        self.workerSetProxyCredentialsSignal.emit(username, password)

    def setProxy(self):
        enabled = self.settings.value("proxy/enabled", False, type=bool)
        if enabled:
            host = self.settings.value("proxy/host", "", type=str)
            port = self.settings.value("proxy/port", 8080, type=int)
            logging.info(f"Set proxy: {host}:{port}")
            self.proxy = QNetworkProxy(QNetworkProxy.HttpProxy, host, port)
            if self.proxyUsername != "":
                self.proxy.setUser(self.proxyUsername)
            if self.proxyPassword != "":
                self.proxy.setPassword(self.proxyPassword)
            self.manager.setProxy(self.proxy)
        else:
            logging.info("Clear proxy")
            self.manager.setProxy(QNetworkProxy(QNetworkProxy.NoProxy))

    @Slot()
    def checkForUpdate(self):
        if IS_MOBILE:
            return
        logging.info(f"Check for updates: {self.latestBuildUrl.toString()}")

        self.setProxy()

        req = QNetworkRequest(self.latestBuildUrl)
        req.setRawHeader(b"Accept", b"application/vnd.github+json")
        req.setRawHeader(b"User-Agent", USER_AGENT)
        reply = self.manager.get(req)
        reply.finished.connect(lambda: self.checkForUpdateRequestFinished(reply))

    @Slot(QNetworkReply)
    def checkForUpdateRequestFinished(self, reply):

        if reply.error() != QNetworkReply.NetworkError.NoError:
            logging.error(f"Network error: {reply.errorString()}")
            self.newBuildError.emit()

            if reply.error() == QNetworkReply.NetworkError.ProxyAuthenticationRequiredError:
                logging.warning("Proxy authentication required")
                self.proxyAuthRequired.emit()

            reply.deleteLater()
            return

        try:
            body = bytes(reply.readAll()).decode(errors="ignore")
            release = json.loads(body)
            logging.debug(f"Fetched release: {json.dumps(release)}")

            newTag = evaluate_update(self.channel, release, self.currentVersion,
                                     self.currentBuildId, self.currentBranch)
            if newTag:
                logging.info(f"New update available on the {self.channel} channel: {newTag}")
            else:
                logging.info("No new update available")
            self.newBuildFound.emit(newTag)
        except Exception as e:
            logging.error(f"Failed in update check: {e}")
            self.newBuildError.emit()

        reply.deleteLater()
