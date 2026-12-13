import asyncio
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal, Slot, QObject, QPoint
from PySide6.QtGui import QIcon, QPalette
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QStyle,
    QStyleOptionTab,
    QStylePainter,
    QTabBar,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QMenuBar,
    QMenu,
    QSpinBox,
)

from downloader.music_downloader import MusicDownloader
from utils.app_paths import get_gui_config_file_path, get_resource_path
from utils.formatters import clean_html_tags
from utils.logger import logger
from utils.network import network
from utils.quality import best_available_fallback_qualities, canonical_quality


class AnchoredComboBox(QComboBox):
    """Use a QMenu as the popup to avoid platform popup glitches with QComboBox."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._popup_menu = QMenu(self)
        self._popup_menu.triggered.connect(self._on_menu_triggered)

    def showPopup(self) -> None:
        self._popup_menu.clear()
        current = self.currentIndex()

        for i in range(self.count()):
            action = self._popup_menu.addAction(self.itemText(i))
            action.setData(i)
            action.setCheckable(True)
            action.setChecked(i == current)

        try:
            self._popup_menu.setMinimumWidth(self.width())
        except Exception:
            pass

        self._popup_menu.popup(self.mapToGlobal(QPoint(0, self.height())))

    def hidePopup(self) -> None:
        try:
            self._popup_menu.close()
        except Exception:
            pass
        super().hidePopup()

    def _on_menu_triggered(self, action):
        try:
            index = int(action.data())
        except Exception:
            return

        if 0 <= index < self.count():
            self.setCurrentIndex(index)
            try:
                self.activated[int].emit(index)
            except Exception:
                pass

        try:
            self._popup_menu.close()
        except Exception:
            pass


class HorizontalTextTabBar(QTabBar):
    """西侧标签栏使用横向文本展示，避免中文竖排。"""

    def tabSizeHint(self, index):
        size = super().tabSizeHint(index)
        size.transpose()

        metrics = self.fontMetrics()
        max_text_width = 0
        for i in range(self.count()):
            max_text_width = max(
                max_text_width, metrics.horizontalAdvance(self.tabText(i) or "")
            )

        desired_width = max(132, min(max_text_width + 40, 210))
        desired_height = max(34, min(metrics.height() + 16, 44))

        size.setWidth(max(size.width(), desired_width))
        size.setHeight(max(size.height(), desired_height))
        return size

    def paintEvent(self, _event):
        painter = QStylePainter(self)
        option = QStyleOptionTab()

        for index in range(self.count()):
            self.initStyleOption(option, index)
            painter.drawControl(QStyle.ControlElement.CE_TabBarTabShape, option)
            # Draw the label ourselves to keep it horizontal while still using the
            # :vertical QSS for the tab shape. Let the stylesheet drive colors.
            text_rect = option.rect.adjusted(12, 0, -12, 0)
            elided = self.fontMetrics().elidedText(
                option.text,
                Qt.TextElideMode.ElideRight,
                max(0, text_rect.width()),
            )
            painter.setPen(option.palette.color(QPalette.ColorRole.ButtonText))
            painter.drawText(
                text_rect,
                Qt.AlignmentFlag.AlignCenter,
                elided,
            )


class WorkerThread(QThread):
    """工作线程，处理异步任务"""

    update_signal = Signal(dict)
    error_signal = Signal(str)
    progress_signal = Signal(int, int)  # 当前进度, 总进度

    def __init__(self, task_type, api=None, downloader=None, params=None):
        super().__init__()
        self.task_type = task_type
        self.api = api
        self.downloader = downloader
        self.params = params or {}

    async def run_task(self):
        """执行异步任务的主方法"""
        try:
            # 搜索相关任务
            if self.task_type in ["search_song", "search_album", "search_playlist"]:
                await self._handle_search_task()

            # 获取详情相关任务
            elif self.task_type in ["get_album_songs", "get_playlist"]:
                await self._handle_detail_task()

            # 下载相关任务
            elif self.task_type in [
                "download_song",
                "download_multiple",
                "search_and_download",
                "batch_search_and_download",
            ]:
                await self._handle_download_task()

            # 歌单链接相关任务
            elif self.task_type in [
                "get_playlist_from_link",
                "get_daily_recommendations",
                "search_playlist_link_songs",
                "search_playlist_link_songs_one_by_one",
            ]:
                await self._handle_playlist_link_task()

        except Exception as e:
            self.error_signal.emit(str(e))

    async def _handle_search_task(self):
        """处理搜索任务"""
        query = self.params["query"]
        limit = self.params.get("limit", 20)
        page = self.params.get("page", 1)

        if self.task_type == "search_song":
            result = await self.api.search(query, limit, page)
        elif self.task_type == "search_album":
            result = await self.api.search_album(query, limit, page)
        elif self.task_type == "search_playlist":
            result = await self.api.search_playlist(query, limit, page)

        self.update_signal.emit({"type": "search_result", "data": result})

    async def _handle_detail_task(self):
        """处理获取详情任务"""
        if self.task_type == "get_album_songs":
            result = await self.api.album_detail(self.params["album_mid"])
            self.update_signal.emit({"type": "album_songs", "data": result})
        elif self.task_type == "get_playlist":
            result = await self.api.playlist_detail(self.params["disstid"])
            self.update_signal.emit({"type": "playlist_songs", "data": result})

    async def _handle_download_task(self):
        """处理下载任务"""
        if self.task_type == "download_song":
            await self._download_single_song()
        elif self.task_type == "download_multiple":
            await self._download_multiple_songs()
        elif self.task_type == "search_and_download":
            await self._search_and_download_single()
        elif self.task_type == "batch_search_and_download":
            await self._batch_search_and_download()

    async def _download_single_song(self):
        """下载单首歌曲"""
        song_info = self.params["song_info"]
        filetype = self.params["filetype"]
        download_dir = self.params.get("download_dir")

        song_name = (song_info or {}).get("name", "")
        singer_text = self._get_singer_names((song_info or {}).get("singer", []))

        def progress_callback(downloaded: int, total: int) -> None:
            percent = int(downloaded / total * 100) if total else 0
            self.update_signal.emit(
                {
                    "type": "download_file_progress",
                    "data": {
                        "song_name": song_name,
                        "singer": singer_text,
                        "percent": percent,
                    },
                }
            )

        result = await self.downloader.download_song(
            song_info,
            download_dir,
            filetype,
            return_info=True,
            progress_callback=progress_callback,
        )
        ok = bool(result and result.get("path"))
        path = str(result["path"]) if ok else None
        quality_requested = (
            result.get("quality_requested", filetype) if result else filetype
        )
        quality_used = result.get("quality_used") if result else None

        self.update_signal.emit(
            {
                "type": "download_complete",
                "data": {
                    "success": ok,
                    "path": path,
                    "song_name": song_info["name"],
                    "singer": self._get_singer_names(song_info.get("singer", [])),
                    "quality_requested": quality_requested,
                    "quality_used": quality_used,
                },
            }
        )

    async def _download_multiple_songs(self):
        """批量下载歌曲"""
        songs = self.params["songs"]
        filetype = self.params["filetype"]
        download_dir = self.params.get("download_dir")
        total = len(songs)

        concurrent_limit = int(self.params.get("concurrency", 4) or 4)
        concurrent_limit = max(1, min(concurrent_limit, total or 1))
        semaphore = asyncio.Semaphore(concurrent_limit)

        async def download_single(song_info: dict) -> dict:
            song_name = (song_info or {}).get("name", "")
            singer_text = self._get_singer_names((song_info or {}).get("singer", []))

            async with semaphore:
                try:

                    def progress_callback(downloaded: int, total: int) -> None:
                        percent = int(downloaded / total * 100) if total else 0
                        self.update_signal.emit(
                            {
                                "type": "download_file_progress",
                                "data": {
                                    "song_name": song_name,
                                    "singer": singer_text,
                                    "percent": percent,
                                },
                            }
                        )

                    result = await self.downloader.download_song(
                        song_info,
                        download_dir,
                        filetype,
                        return_info=True,
                        progress_callback=progress_callback,
                    )
                except Exception as e:
                    logger.warning(f"下载歌曲异常: {song_name} - {singer_text}: {e}")
                    result = None

            ok = bool(result and result.get("path"))
            path = str(result["path"]) if ok else None
            quality_requested = (
                result.get("quality_requested", filetype) if result else filetype
            )
            quality_used = result.get("quality_used") if result else None

            return {
                "success": ok,
                "path": path,
                "song_name": song_name,
                "singer": singer_text,
                "quality_requested": quality_requested,
                "quality_used": quality_used,
            }

        self.progress_signal.emit(0, total)
        tasks = [asyncio.create_task(download_single(song_info)) for song_info in songs]
        completed = 0

        for finished in asyncio.as_completed(tasks):
            item = await finished
            completed += 1
            self.progress_signal.emit(completed, total)
            item.update({"current": completed, "total": total})
            self.update_signal.emit({"type": "download_progress", "data": item})

        self.update_signal.emit({"type": "download_all_complete"})

    async def _search_and_download_single(self):
        """搜索并下载单首歌曲"""
        query = f"{self.params['song_name']} {self.params['singer_name']}"
        search_result = await self.api.search(query, 1, 1)

        if not search_result or not search_result.get("songs"):
            self._emit_download_failed(
                self.params["song_name"], self.params["singer_name"]
            )
            return

        song_info = search_result["songs"][0]
        filetype = self.params["filetype"]
        download_dir = self.params.get("download_dir")

        song_name = (song_info or {}).get("name", "")
        singer_text = self._get_singer_names((song_info or {}).get("singer", []))

        def progress_callback(downloaded: int, total: int) -> None:
            percent = int(downloaded / total * 100) if total else 0
            self.update_signal.emit(
                {
                    "type": "download_file_progress",
                    "data": {
                        "song_name": song_name,
                        "singer": singer_text,
                        "percent": percent,
                    },
                }
            )

        result = await self.downloader.download_song(
            song_info,
            download_dir,
            filetype,
            return_info=True,
            progress_callback=progress_callback,
        )
        ok = bool(result and result.get("path"))
        path = str(result["path"]) if ok else None
        quality_requested = (
            result.get("quality_requested", filetype) if result else filetype
        )
        quality_used = result.get("quality_used") if result else None

        self.update_signal.emit(
            {
                "type": "download_complete",
                "data": {
                    "success": ok,
                    "path": path,
                    "song_name": self.params["song_name"],
                    "singer": self.params["singer_name"],
                    "quality_requested": quality_requested,
                    "quality_used": quality_used,
                },
            }
        )

    async def _batch_search_and_download(self):
        """批量搜索并下载歌曲"""
        songs = self.params["songs"]
        filetype = self.params["filetype"]
        download_dir = self.params.get("download_dir")
        total = len(songs)

        for i, song in enumerate(songs):
            self.progress_signal.emit(i, total)

            query = f"{song['name']} {song['artist']}"
            search_result = await self.api.search(query, 1, 1)

            success = False
            path = None
            quality_requested = filetype
            quality_used = None

            if search_result and search_result.get("songs"):
                song_info = search_result["songs"][0]
                song_name = (song_info or {}).get("name", song.get("name", ""))
                singer_text = self._get_singer_names(
                    (song_info or {}).get("singer", [])
                )

                def progress_callback(downloaded: int, total: int) -> None:
                    percent = int(downloaded / total * 100) if total else 0
                    self.update_signal.emit(
                        {
                            "type": "download_file_progress",
                            "data": {
                                "song_name": song_name,
                                "singer": singer_text,
                                "percent": percent,
                            },
                        }
                    )

                result = await self.downloader.download_song(
                    song_info,
                    download_dir,
                    filetype,
                    return_info=True,
                    progress_callback=progress_callback,
                )
                success = bool(result and result.get("path"))
                path = str(result["path"]) if success else None
                quality_requested = (
                    result.get("quality_requested", filetype) if result else filetype
                )
                quality_used = result.get("quality_used") if result else None

            self.update_signal.emit(
                {
                    "type": "download_progress",
                    "data": {
                        "current": i + 1,
                        "total": total,
                        "success": success,
                        "path": path,
                        "song_name": song["name"],
                        "singer": song["artist"],
                        "quality_requested": quality_requested,
                        "quality_used": quality_used,
                    },
                }
            )

        self.update_signal.emit({"type": "download_all_complete"})

    async def _handle_playlist_link_task(self):
        """处理歌单链接相关任务"""
        if self.task_type == "get_playlist_from_link":
            url = self.params.get("url", "")
            result = await self.api.playlist_from_link(url)
            self.update_signal.emit(
                {
                    "type": "playlist_link_result",
                    "data": result,
                }
            )
        elif self.task_type == "get_daily_recommendations":
            fallback_url = self.params.get("fallback_url") or ""
            result = await self.api.daily_recommendations(fallback_url)
            self.update_signal.emit(
                {
                    "type": "playlist_link_result",
                    "data": result,
                }
            )
        elif self.task_type == "search_playlist_link_songs":
            await self._search_playlist_link_songs()
        elif self.task_type == "search_playlist_link_songs_one_by_one":
            await self._search_playlist_link_songs_concurrent()

    async def _search_playlist_link_songs(self):
        """搜索歌单链接中的歌曲"""
        songs = self.params["songs"]
        detailed_songs = []
        total = len(songs)

        for i, song_str in enumerate(songs):
            self.progress_signal.emit(i, total)
            song_info = await self._search_single_song_from_string(song_str)
            detailed_songs.append(song_info)

        self.update_signal.emit(
            {"type": "playlist_link_songs_details", "data": detailed_songs}
        )

    async def _search_playlist_link_songs_concurrent(self):
        """并发搜索歌单链接中的歌曲"""
        songs = self.params["songs"]
        total = len(songs)

        async def search_single_song(index, song_str):
            song_info = await self._search_single_song_from_string(song_str)
            self.update_signal.emit(
                {
                    "type": "single_song_search_result",
                    "index": index,
                    "song_info": song_info,
                    "total": total,
                    "current": index + 1,
                }
            )
            return song_info

        # 创建所有搜索任务
        tasks = [search_single_song(i, song_str) for i, song_str in enumerate(songs)]

        # 控制并发数量
        concurrent_limit = 5
        completed = 0

        while completed < len(tasks):
            batch = tasks[completed : completed + concurrent_limit]
            await asyncio.gather(*batch)
            completed += len(batch)
            self.progress_signal.emit(completed, total)

        self.update_signal.emit(
            {"type": "playlist_link_search_complete", "total": total}
        )

    async def _search_single_song_from_string(self, song_str):
        """从字符串搜索单首歌曲"""
        parts = song_str.split(" - ", 1)
        song_name = parts[0].strip() if parts else song_str
        artist_name = parts[1].strip() if len(parts) > 1 else ""

        query = f"{song_name} {artist_name}"
        search_result = await self.api.search(query, 1, 1)

        if search_result and search_result.get("songs"):
            return search_result["songs"][0]
        return None

    def _get_singer_names(self, singers):
        """获取歌手名称字符串"""
        if isinstance(singers, list):
            return ", ".join(
                [
                    (
                        clean_html_tags(s.get("name", str(s)))
                        if isinstance(s, dict)
                        else clean_html_tags(str(s))
                    )
                    for s in singers
                ]
            )
        elif isinstance(singers, dict):
            return clean_html_tags(singers.get("name", "未知歌手"))
        return clean_html_tags(str(singers)) if singers else "未知歌手"

    def _emit_download_failed(self, song_name, singer_name):
        """发送下载失败信号"""
        self.update_signal.emit(
            {
                "type": "download_complete",
                "data": {
                    "success": False,
                    "path": None,
                    "song_name": song_name,
                    "singer": singer_name,
                },
            }
        )

    def run(self):
        logger.info(f"Starting new thread for task: {self.task_type}")
        try:
            with asyncio.Runner() as runner:
                try:
                    runner.run(self.run_task())
                finally:
                    runner.run(network.close())
        except Exception as e:
            logger.error(f"Error in thread: {e}")
            import traceback

            traceback.print_exc()
        logger.info(f"Thread completed for task: {self.task_type}")


class QQMusicDownloaderGUI(QMainWindow):
    """QQ音乐下载器GUI"""

    def __init__(self):
        super().__init__()
        self.downloader = MusicDownloader()
        # 扫码登录、自动续期和退出登录都应立即作用于下载任务。
        self.api = self.downloader.qq_music_api

        # 设置配置文件路径
        self.config_file = get_gui_config_file_path()
        self.config_dir = self.config_file.parent

        # 存储搜索结果
        self.search_results = []
        self.album_songs = []
        self.playlist_songs = []
        self.daily_songs = []
        self.daily_original_songs = []

        # 设置下载路径
        self.download_path = str(Path.home() / "Downloads")

        # 默认音质设置
        self._saved_quality = "320"  # 添加默认音质设置
        self.concurrent_downloads = 5

        # 存储当前活动的工作线程
        self.current_worker = None

        # 初始化日志显示区域
        self.log_text = None

        # 加载配置
        self.load_config()

        # 初始化UI，应该放在所有属性初始化之后
        self.initUI()

        # 歌单/每日推荐：用于“一键下载每日推荐”的状态
        self._auto_download_after_playlist_fetch = False
        self._last_playlist_source = ""
        self._active_playlist_fetch_source = ""
        self._daily_auto_refresh_done = False

        # 注册日志处理器
        self.setup_logger(enable_ui_log=False)

        # 检查登录状态并自动刷新凭据
        self.check_login_status()

    def initUI(self):
        """初始化UI"""
        self.setWindowTitle("QQ音乐下载器")
        self.setWindowIcon(QIcon(str(get_resource_path("ui", "icon.ico"))))
        self.setGeometry(100, 100, 1800, 875)

        # 创建菜单栏
        self.create_menu_bar()

        # 主布局
        main_widget = QWidget()
        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(24, 20, 24, 20)
        main_layout.setSpacing(18)

        # 搜索部分
        search_card = QWidget()
        search_card.setObjectName("card")
        search_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        search_layout = QHBoxLayout(search_card)
        search_layout.setContentsMargins(12, 10, 12, 10)
        search_layout.setSpacing(10)

        # 搜索类型选择
        self.search_type_combo = AnchoredComboBox()
        self.search_type_combo.addItems(["单曲搜索", "专辑搜索", "歌单搜索"])
        search_layout.addWidget(QLabel("搜索类型:"))
        search_layout.addWidget(self.search_type_combo)

        # 搜索框和按钮
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("输入关键词搜索...")
        self.search_input.returnPressed.connect(self.search)

        self.limit_spinbox = QSpinBox()
        self.limit_spinbox.setRange(1, 100)
        self.limit_spinbox.setValue(20)
        self.limit_spinbox.setToolTip("搜索结果条数 (1-100)")

        self.search_btn = QPushButton("搜索")
        self.search_btn.setProperty("primary", True)
        self.search_btn.clicked.connect(self.search)

        search_layout.addWidget(self.search_input, 1)
        search_layout.addWidget(QLabel("条目数:"))
        search_layout.addWidget(self.limit_spinbox)
        search_layout.addWidget(self.search_btn)

        main_layout.addWidget(search_card)

        # 选项卡组件
        self.tabs = QTabWidget()
        self.tabs.setObjectName("mainTabs")
        self.tabs.setTabBar(HorizontalTextTabBar())
        self.tabs.setDocumentMode(True)
        self.tabs.setTabPosition(QTabWidget.TabPosition.West)
        self.tabs.tabBar().setExpanding(False)
        self.tabs.tabBar().setElideMode(Qt.TextElideMode.ElideNone)
        self.tabs.setMovable(False)
        self.tabs.setUsesScrollButtons(False)

        # 搜索结果标签页
        self.search_tab = QWidget()
        search_tab_layout = QVBoxLayout(self.search_tab)
        search_tab_layout.setContentsMargins(12, 12, 12, 12)
        search_tab_layout.setSpacing(12)

        # 搜索结果表格
        self.result_table = QTableWidget()
        self._setup_song_table()
        self.result_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.result_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.result_table.setAlternatingRowColors(True)
        self.result_table.setShowGrid(False)
        self.result_table.verticalHeader().setVisible(False)
        self.result_table.verticalHeader().setDefaultSectionSize(40)

        search_tab_layout.addWidget(self.result_table)

        # 批量下载按钮
        batch_download_layout = QHBoxLayout()
        batch_download_layout.setSpacing(8)
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.clicked.connect(self.select_all_songs)

        self.batch_download_btn = QPushButton("批量下载选中歌曲")
        self.batch_download_btn.setProperty("primary", True)
        self.batch_download_btn.clicked.connect(self.batch_download)

        batch_download_layout.addWidget(self.select_all_btn)
        batch_download_layout.addWidget(self.batch_download_btn)
        batch_download_layout.addStretch()

        search_tab_layout.addLayout(batch_download_layout)

        # 下载设置标签页
        self.settings_tab = QWidget()
        settings_outer = QVBoxLayout(self.settings_tab)
        settings_outer.setContentsMargins(24, 24, 24, 24)
        settings_outer.setSpacing(20)
        settings_outer.setAlignment(Qt.AlignmentFlag.AlignTop)

        # ── 卡片 1：存储位置 ──
        path_card = QWidget()
        path_card.setObjectName("card")
        path_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        path_card_layout = QVBoxLayout(path_card)
        path_card_layout.setContentsMargins(20, 16, 20, 16)
        path_card_layout.setSpacing(10)

        path_title = QLabel("存储位置")
        path_title.setObjectName("sectionTitle")
        path_card_layout.addWidget(path_title)

        path_row = QHBoxLayout()
        path_row.setSpacing(10)
        self.path_input = QLineEdit(self.download_path)
        self.path_input.setReadOnly(True)
        path_row.addWidget(self.path_input, 1)
        self.browse_btn = QPushButton("浏览...")
        self.browse_btn.clicked.connect(self.browse_path)
        path_row.addWidget(self.browse_btn)
        path_card_layout.addLayout(path_row)

        settings_outer.addWidget(path_card)

        # ── 卡片 2：音质偏好 ──
        quality_card = QWidget()
        quality_card.setObjectName("card")
        quality_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        quality_card_layout = QVBoxLayout(quality_card)
        quality_card_layout.setContentsMargins(20, 16, 20, 16)
        quality_card_layout.setSpacing(12)

        quality_title = QLabel("音质偏好")
        quality_title.setObjectName("sectionTitle")
        quality_card_layout.addWidget(quality_title)

        quality_desc = QLabel("选择下载歌曲时优先使用的音质格式")
        quality_desc.setObjectName("mutedLabel")
        quality_card_layout.addWidget(quality_desc)

        # 标准音质行
        standard_row = QHBoxLayout()
        standard_row.setSpacing(16)
        self.quality_m4a = QRadioButton("M4A")
        self.quality_128 = QRadioButton("MP3 128k")
        self.quality_320 = QRadioButton("MP3 320k")
        self.quality_flac = QRadioButton("FLAC 无损")
        standard_row.addWidget(self.quality_m4a)
        standard_row.addWidget(self.quality_128)
        standard_row.addWidget(self.quality_320)
        standard_row.addWidget(self.quality_flac)
        standard_row.addStretch()
        quality_card_layout.addLayout(standard_row)

        # 高品质行
        hires_row = QHBoxLayout()
        hires_row.setSpacing(16)
        self.quality_ATMOS_51 = QRadioButton("臻品音质 2.0")
        self.quality_ATMOS_2 = QRadioButton("臻品全景声 2.0")
        self.quality_MASTER = QRadioButton("臻品母带 2.0")
        hires_row.addWidget(self.quality_ATMOS_51)
        hires_row.addWidget(self.quality_ATMOS_2)
        hires_row.addWidget(self.quality_MASTER)
        hires_row.addStretch()
        quality_card_layout.addLayout(hires_row)

        # 根据保存的设置选择音质
        quality_map = {
            "m4a": self.quality_m4a,
            "128": self.quality_128,
            "320": self.quality_320,
            "flac": self.quality_flac,
            "ATMOS_51": self.quality_ATMOS_51,
            "ATMOS_2": self.quality_ATMOS_2,
            "MASTER": self.quality_MASTER,
        }
        selected_quality = quality_map.get(self._saved_quality, self.quality_320)
        selected_quality.setChecked(True)

        for radio in [
            self.quality_m4a,
            self.quality_128,
            self.quality_320,
            self.quality_flac,
            self.quality_ATMOS_51,
            self.quality_ATMOS_2,
            self.quality_MASTER,
        ]:
            radio.toggled.connect(self.save_config)

        settings_outer.addWidget(quality_card)

        # ── 卡片 3：下载性能 ──
        perf_card = QWidget()
        perf_card.setObjectName("card")
        perf_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        perf_card_layout = QVBoxLayout(perf_card)
        perf_card_layout.setContentsMargins(20, 16, 20, 16)
        perf_card_layout.setSpacing(10)

        perf_title = QLabel("下载性能")
        perf_title.setObjectName("sectionTitle")
        perf_card_layout.addWidget(perf_title)

        perf_row = QHBoxLayout()
        perf_row.setSpacing(10)
        perf_label = QLabel("同时下载数量")
        perf_row.addWidget(perf_label)

        self.concurrent_spinbox = QSpinBox()
        self.concurrent_spinbox.setRange(1, 10)
        self.concurrent_spinbox.setValue(int(self.concurrent_downloads or 5))
        self.concurrent_spinbox.setFixedWidth(100)
        self.concurrent_spinbox.setToolTip(
            "同时下载歌曲的数量，数值越大速度越快但占用更多带宽"
        )
        self.concurrent_spinbox.valueChanged.connect(self.save_config)
        perf_row.addWidget(self.concurrent_spinbox)

        perf_hint = QLabel("建议 3 ~ 6，过高可能导致限速")
        perf_hint.setObjectName("mutedLabel")
        perf_row.addWidget(perf_hint)
        perf_row.addStretch()
        perf_card_layout.addLayout(perf_row)

        settings_outer.addWidget(perf_card)
        settings_outer.addStretch()

        # 下载记录标签
        self.download_tab = QWidget()
        download_layout = QVBoxLayout(self.download_tab)
        download_layout.setContentsMargins(12, 12, 12, 12)
        download_layout.setSpacing(10)

        self.download_table = QTableWidget()
        self.download_table.setColumnCount(7)
        self.download_table.setHorizontalHeaderLabels(
            ["歌曲名", "歌手", "音质", "进度", "状态", "保存路径", "操作"]
        )
        self.download_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.download_table.horizontalHeader().setSectionResizeMode(
            5, QHeaderView.ResizeMode.Stretch
        )
        self.download_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Fixed
        )
        self.download_table.horizontalHeader().setSectionResizeMode(
            6, QHeaderView.ResizeMode.Fixed
        )
        self.download_table.setColumnWidth(3, 120)
        self.download_table.setColumnWidth(6, 120)
        self.download_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.download_table.setAlternatingRowColors(True)
        self.download_table.setShowGrid(False)
        self.download_table.verticalHeader().setVisible(False)
        self.download_table.verticalHeader().setDefaultSectionSize(40)

        download_layout.addWidget(self.download_table)

        # 下载进度 + 操作按钮
        progress_layout = QHBoxLayout()
        progress_layout.setSpacing(12)
        progress_layout.addWidget(QLabel("总体进度:"))
        self.progress_bar = QProgressBar()
        progress_layout.addWidget(self.progress_bar, 1)

        self.clear_completed_btn = QPushButton("清除已完成")
        self.clear_completed_btn.clicked.connect(self.clear_completed_downloads)
        progress_layout.addWidget(self.clear_completed_btn)

        self.clear_all_downloads_btn = QPushButton("清除全部")
        self.clear_all_downloads_btn.clicked.connect(self.clear_all_downloads)
        progress_layout.addWidget(self.clear_all_downloads_btn)

        download_layout.addLayout(progress_layout)

        # 标签页统一在创建完毕后按顺序添加

        # 添加歌单链接下载选项卡
        self.playlist_link_tab = QWidget()
        playlist_link_layout = QVBoxLayout(self.playlist_link_tab)
        playlist_link_layout.setContentsMargins(12, 12, 12, 12)
        playlist_link_layout.setSpacing(12)

        # 歌单链接输入区域
        link_row_layout = QHBoxLayout()
        link_row_layout.setSpacing(12)

        link_form_card = QWidget()
        link_form_card.setObjectName("card")
        link_form_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        link_form_layout = QHBoxLayout(link_form_card)
        link_form_layout.setContentsMargins(12, 10, 12, 10)
        link_form_layout.setSpacing(8)
        link_form_layout.addWidget(QLabel("歌单链接:"))

        self.playlist_link_input = QLineEdit()
        self.playlist_link_input.setPlaceholderText("输入QQ音乐歌单链接...")
        self.playlist_link_input.returnPressed.connect(self.get_playlist_from_link)
        link_form_layout.addWidget(self.playlist_link_input, 1)

        self.get_playlist_btn = QPushButton("获取歌单")
        self.get_playlist_btn.clicked.connect(self.get_playlist_from_link)
        link_form_layout.addWidget(self.get_playlist_btn)

        link_row_layout.addWidget(link_form_card, 1)

        playlist_link_layout.addLayout(link_row_layout)

        # 歌单信息区域
        self.playlist_info_label = QLabel("歌单信息: ")
        self.playlist_info_label.setObjectName("mutedLabel")
        playlist_link_layout.addWidget(self.playlist_info_label)

        # 歌单歌曲列表
        self.playlist_link_table = QTableWidget()
        self.playlist_link_table.setColumnCount(7)
        self.playlist_link_table.setHorizontalHeaderLabels(
            ["", "歌曲名", "歌手", "专辑", "时长", "可用格式", "操作"]
        )
        self._clear_checkbox_column_header(self.playlist_link_table)
        playlist_header = self.playlist_link_table.horizontalHeader()
        playlist_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        playlist_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        playlist_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        playlist_header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        playlist_header.setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        self.playlist_link_table.setColumnWidth(2, 150)
        self.playlist_link_table.setColumnWidth(3, 130)
        self.playlist_link_table.setColumnWidth(5, 320)
        self.playlist_link_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.playlist_link_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.playlist_link_table.setAlternatingRowColors(True)
        self.playlist_link_table.setShowGrid(False)
        self.playlist_link_table.verticalHeader().setVisible(False)
        self.playlist_link_table.verticalHeader().setDefaultSectionSize(40)
        self.playlist_link_table.setColumnWidth(0, 28)
        self._apply_operation_column_width(self.playlist_link_table)

        playlist_link_layout.addWidget(self.playlist_link_table)

        # 批量下载按钮
        batch_download_layout = QHBoxLayout()
        batch_download_layout.setSpacing(8)
        self.select_all_link_btn = QPushButton("全选")
        self.select_all_link_btn.clicked.connect(self.select_all_playlist_link_songs)

        self.download_all_link_btn = QPushButton("下载全部")
        self.download_all_link_btn.setProperty("primary", True)
        self.download_all_link_btn.clicked.connect(self.download_all_from_link)

        self.batch_download_link_btn = QPushButton("批量下载选中歌曲")
        self.batch_download_link_btn.clicked.connect(self.batch_download_from_link)

        batch_download_layout.addWidget(self.select_all_link_btn)
        batch_download_layout.addWidget(self.download_all_link_btn)
        batch_download_layout.addWidget(self.batch_download_link_btn)
        batch_download_layout.addStretch()

        playlist_link_layout.addLayout(batch_download_layout)

        # 每日推荐标签页
        self.daily_tab = QWidget()
        daily_layout = QVBoxLayout(self.daily_tab)
        daily_layout.setContentsMargins(12, 12, 12, 12)
        daily_layout.setSpacing(12)

        daily_header_card = QWidget()
        daily_header_card.setObjectName("card")
        daily_header_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        daily_header_layout = QHBoxLayout(daily_header_card)
        daily_header_layout.setContentsMargins(12, 10, 12, 10)
        daily_header_layout.setSpacing(10)

        daily_title = QLabel("每日推荐")
        daily_title.setObjectName("sectionTitle")
        daily_header_layout.addWidget(daily_title)
        daily_header_layout.addStretch()

        self.get_daily_btn = QPushButton("刷新")
        self.get_daily_btn.clicked.connect(self.fetch_daily_recommendations)
        daily_header_layout.addWidget(self.get_daily_btn)

        self.download_daily_btn = QPushButton("一键下载每日推荐")
        self.download_daily_btn.setProperty("primary", True)
        self.download_daily_btn.clicked.connect(self.download_daily_recommendations)
        daily_header_layout.addWidget(self.download_daily_btn)

        daily_layout.addWidget(daily_header_card)

        self.daily_info_label = QLabel("每日推荐: 未加载")
        self.daily_info_label.setObjectName("mutedLabel")
        daily_layout.addWidget(self.daily_info_label)

        self.daily_table = QTableWidget()
        self.daily_table.setColumnCount(7)
        self.daily_table.setHorizontalHeaderLabels(
            ["", "歌曲名", "歌手", "专辑", "时长", "可用格式", "操作"]
        )
        self._clear_checkbox_column_header(self.daily_table)
        daily_header = self.daily_table.horizontalHeader()
        daily_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        daily_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        daily_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        daily_header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        daily_header.setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        self.daily_table.setColumnWidth(2, 150)
        self.daily_table.setColumnWidth(3, 130)
        self.daily_table.setColumnWidth(5, 320)
        self.daily_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.daily_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.daily_table.setAlternatingRowColors(True)
        self.daily_table.setShowGrid(False)
        self.daily_table.verticalHeader().setVisible(False)
        self.daily_table.verticalHeader().setDefaultSectionSize(40)
        self.daily_table.setColumnHidden(0, False)
        self.daily_table.setColumnWidth(0, 28)
        self._apply_operation_column_width(self.daily_table)

        daily_layout.addWidget(self.daily_table)

        daily_action_layout = QHBoxLayout()
        daily_action_layout.setSpacing(8)
        self.select_all_daily_btn = QPushButton("全选")
        self.select_all_daily_btn.clicked.connect(
            lambda: self.select_all_playlist_link_songs(source="daily")
        )
        daily_action_layout.addWidget(self.select_all_daily_btn)

        self.download_selected_daily_btn = QPushButton("下载选中")
        self.download_selected_daily_btn.setProperty("primary", True)
        self.download_selected_daily_btn.clicked.connect(
            lambda: self.batch_download_from_link(source="daily")
        )
        daily_action_layout.addWidget(self.download_selected_daily_btn)
        daily_action_layout.addStretch()

        daily_layout.addLayout(daily_action_layout)

        # 添加新的日志选项卡
        self.log_tab = QWidget()
        log_layout = QVBoxLayout(self.log_tab)
        log_layout.setContentsMargins(12, 12, 12, 12)
        log_layout.setSpacing(10)

        self.log_table = QTableWidget()
        self.log_table.setObjectName("logTable")
        self.log_table.setColumnCount(3)
        self.log_table.setHorizontalHeaderLabels(["时间", "歌曲", "错误"])
        self.log_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.log_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Stretch
        )
        self.log_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.log_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.log_table.setShowGrid(False)
        self.log_table.verticalHeader().setVisible(False)
        self.log_table.setAlternatingRowColors(True)

        log_layout.addWidget(self.log_table)

        # 清除日志按钮
        clear_log_btn = QPushButton("清除日志")
        clear_log_btn.clicked.connect(self.clear_log)
        log_layout.addWidget(clear_log_btn)

        # 按侧栏顺序添加标签页
        self.tabs.addTab(self.search_tab, "搜索结果")
        self.tabs.addTab(self.daily_tab, "每日推荐30首")
        self.tabs.addTab(self.playlist_link_tab, "歌单链接下载")
        self.tabs.addTab(self.download_tab, "下载进度")
        self.tabs.addTab(self.settings_tab, "下载设置")
        self.tabs.addTab(self.log_tab, "下载错误")

        self.tabs.currentChanged.connect(self.handle_tab_change)

        main_layout.addWidget(self.tabs)

        self.setCentralWidget(main_widget)

    def handle_tab_change(self, index):
        """切换标签页时处理自动刷新"""
        if not hasattr(self, "daily_tab"):
            return
        if self.tabs.widget(index) != self.daily_tab:
            return
        if (
            not getattr(self, "_daily_auto_refresh_done", False)
            or self.daily_table.rowCount() == 0
        ):
            if hasattr(self, "get_daily_btn") and self.get_daily_btn.isEnabled():
                self._daily_auto_refresh_done = True
                self.fetch_daily_recommendations()

    def setup_logger(self, *, enable_ui_log: bool = False):
        """设置日志处理器，将日志消息发送到UI"""
        if not enable_ui_log:
            return

        class UILogHandler(QObject, logging.Handler):
            # 在类级别定义信号
            log_signal = Signal(str)

            def __init__(self, ui_instance):
                QObject.__init__(self)
                logging.Handler.__init__(self)
                self.ui = ui_instance
                # 连接信号到更新函数
                self.log_signal.connect(
                    self.ui.update_log, Qt.ConnectionType.QueuedConnection
                )

            def emit(self, record):
                msg = self.format(record)
                # 使用信号发送日志消息
                self.log_signal.emit(msg)

        # 创建并添加UI日志处理器
        ui_handler = UILogHandler(self)
        formatter = logging.Formatter("[%(levelname)s] %(asctime)s - %(message)s")
        ui_handler.setFormatter(formatter)

        # 添加到logger
        from utils.logger import logger

        logger.add_handler(ui_handler)

    def update_log(self, message):
        """更新日志显示区域"""
        if hasattr(self, "log_table") and self.log_table is not None:
            row = self.log_table.rowCount()
            self.log_table.setRowCount(row + 1)
            self.log_table.setItem(
                row, 0, QTableWidgetItem(datetime.now().strftime("%H:%M:%S"))
            )
            self.log_table.setItem(row, 1, QTableWidgetItem(""))
            self.log_table.setItem(row, 2, QTableWidgetItem(message))

    def check_login_status(self):
        """启动时检查并刷新登录凭据"""
        try:
            import asyncio

            valid = asyncio.run(self.api.validate_credential())
            if not valid:
                QMessageBox.information(
                    self,
                    "登录失效",
                    "登录凭据无效或已过期，请重新登录。",
                )
                self.show_login_dialog()
        except Exception as e:
            QMessageBox.warning(self, "错误", f"检查登录状态时发生错误: {str(e)}")

    def clear_log(self):
        """清除日志显示"""
        if hasattr(self, "log_table") and self.log_table is not None:
            self.log_table.setRowCount(0)

    def get_selected_quality(self) -> str:
        """获取选择的音质"""
        if self.quality_m4a.isChecked():
            return "m4a"
        elif self.quality_128.isChecked():
            return "128"
        elif self.quality_320.isChecked():
            return "320"
        elif self.quality_flac.isChecked():
            return "flac"
        elif self.quality_ATMOS_51.isChecked():
            return "ATMOS_51"
        elif self.quality_ATMOS_2.isChecked():
            return "ATMOS_2"
        elif self.quality_MASTER.isChecked():
            return "MASTER"
        return "320"  # 默认

    def get_concurrent_downloads(self) -> int:
        spin = getattr(self, "concurrent_spinbox", None)
        if isinstance(spin, QSpinBox):
            return int(spin.value())
        try:
            return max(1, int(getattr(self, "concurrent_downloads", 4) or 4))
        except Exception:
            return 4

    def _get_playlist_tab_download_dir(self, source: str | None = None) -> Path:
        """歌单链接/每日推荐页的下载目录（每日推荐按日期分文件夹）"""
        base_dir = Path(self.download_path)
        if (source or getattr(self, "_last_playlist_source", "")) == "daily":
            date_str = datetime.now().strftime("%Y-%m-%d")
            return base_dir / "每日推荐" / date_str
        return base_dir

    @Slot()
    def search(self):
        """执行搜索"""
        query = self.search_input.text().strip()
        if not query:
            QMessageBox.warning(self, "提示", "请输入搜索关键词")
            return

        search_type_index = self.search_type_combo.currentIndex()
        limit = self.limit_spinbox.value()
        self.result_table.setRowCount(0)  # 清空表格

        # 每次都创建新的工作线程
        if search_type_index == 0:  # 单曲搜索
            worker = WorkerThread(
                "search_song", api=self.api, params={"query": query, "limit": limit}
            )
        elif search_type_index == 1:  # 专辑搜索
            worker = WorkerThread(
                "search_album", api=self.api, params={"query": query, "limit": limit}
            )
        elif search_type_index == 2:  # 歌单搜索
            worker = WorkerThread(
                "search_playlist", api=self.api, params={"query": query, "limit": limit}
            )

        # 连接信号
        worker.update_signal.connect(self.handle_worker_update)
        worker.error_signal.connect(self.handle_worker_error)

        # 保存引用以防止垃圾回收
        self.current_worker = worker
        worker.start()

    @Slot(dict)
    def handle_worker_update(self, data):
        """处理工作线程的更新信号"""
        update_type = data["type"]

        # 特殊处理下载完成的情况，因为它没有data字段
        if update_type == "download_all_complete":
            self.progress_bar.setValue(100)
            QMessageBox.information(self, "下载完成", "所有选中的歌曲已下载完成！")
            return

        update_data = data["data"]

        if update_type == "search_result":
            self.display_search_results(update_data)

        elif update_type == "album_songs":
            self.album_songs = update_data["songList"]
            self.display_album_songs(update_data)

        elif update_type == "playlist_songs":
            if update_data.get("code") == 0:
                songs = update_data.get("songs", [])
                self.playlist_songs = songs
                self.display_playlist_songs(update_data)
            else:
                error_msg = update_data.get("error", "未知错误")
                logger.warning(f"获取歌单歌曲失败: {error_msg}")

        elif update_type == "download_complete":
            self.update_download_record(update_data)

        elif update_type == "download_progress":
            self.update_download_progress(update_data)

        elif update_type == "download_file_progress":
            self.update_download_file_progress(update_data)

    @Slot(str)
    def handle_worker_error(self, error_msg):
        """处理工作线程的错误信号"""
        task_type = getattr(getattr(self, "current_worker", None), "task_type", "")
        download_tasks = {
            "download_song",
            "download_multiple",
            "search_and_download",
            "batch_search_and_download",
        }
        if task_type in download_tasks:
            QMessageBox.warning(self, "下载错误", error_msg)
            self._append_download_error("", "", error_msg)
        else:
            logger.warning(f"发生错误: {error_msg}")

        # 避免某些任务出错后按钮一直处于禁用状态
        for btn_name in ("get_playlist_btn", "get_daily_btn", "download_daily_btn"):
            btn = getattr(self, btn_name, None)
            if btn is not None:
                try:
                    btn.setEnabled(True)
                except Exception:
                    pass

        # 取消自动下载标记（如“一键下载每日推荐”）
        if hasattr(self, "_auto_download_after_playlist_fetch"):
            self._auto_download_after_playlist_fetch = False

        if task_type in {"get_playlist_from_link", "get_daily_recommendations"}:
            source = "daily" if task_type == "get_daily_recommendations" else "link"
            label = self._get_playlist_info_label(source)
            if label is not None:
                prefix = "获取每日推荐失败" if source == "daily" else "获取歌单失败"
                title = "每日推荐" if source == "daily" else "歌单信息"
                label.setText(f"{title}: {prefix}")

    @Slot(int, int)
    def handle_progress_update(self, current, total):
        """处理下载进度更新"""
        progress = int(current / total * 100) if total > 0 else 0
        self.progress_bar.setValue(progress)

    def display_search_results(self, result):
        """显示搜索结果"""
        search_type = self.search_type_combo.currentIndex()

        if search_type == 0:  # 单曲
            self._display_song_results(result["songs"])
        elif search_type == 1:  # 专辑
            self._display_album_results(result["albums"])
        elif search_type == 2:  # 歌单
            self._display_playlist_results(result["playlists"])

    def _display_song_results(self, songs):
        """显示歌曲搜索结果"""
        self.search_results = songs
        self._setup_song_table()

        self.result_table.setRowCount(len(songs))
        for i, song in enumerate(songs):
            self._fill_song_row(i, song, self.search_results)

    def _display_album_results(self, albums):
        """显示专辑搜索结果"""
        self.search_results = albums

        # 清空表格内容，包括所有的widget
        self.result_table.clearContents()
        self.result_table.setRowCount(0)

        self.result_table.setColumnCount(4)
        self.result_table.setHorizontalHeaderLabels(
            ["专辑名", "歌手", "发行时间", "操作"]
        )
        header = self.result_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.result_table.setColumnWidth(3, 120)

        self.result_table.setRowCount(len(albums))
        for i, album in enumerate(albums):
            self._fill_album_row(i, album)

    def _display_playlist_results(self, playlists):
        """显示歌单搜索结果"""
        self.search_results = playlists

        # 清空表格内容，包括所有的widget
        self.result_table.clearContents()
        self.result_table.setRowCount(0)

        self.result_table.setColumnCount(4)
        self.result_table.setHorizontalHeaderLabels(
            ["歌单名", "创建者", "歌曲数量", "操作"]
        )
        header = self.result_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.result_table.setColumnWidth(3, 120)

        self.result_table.setRowCount(len(playlists))
        for i, playlist in enumerate(playlists):
            self._fill_playlist_row(i, playlist)

    def _setup_song_table(self):
        """设置歌曲表格的列"""
        # 清空表格内容，包括所有的widget
        self.result_table.clearContents()
        self.result_table.setRowCount(0)

        self.result_table.setColumnCount(7)
        self.result_table.setHorizontalHeaderLabels(
            ["", "歌曲名", "歌手", "专辑", "时长", "可用格式", "操作"]
        )
        self._clear_checkbox_column_header(self.result_table)
        header = self.result_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        self.result_table.setColumnWidth(0, 28)
        self.result_table.setColumnWidth(2, 150)
        self.result_table.setColumnWidth(3, 130)
        self.result_table.setColumnWidth(5, 320)
        self.result_table.setColumnWidth(3, 160)
        self._apply_operation_column_width(self.result_table)

    def _apply_operation_column_width(self, table: QTableWidget):
        """统一设置操作列宽度，避免按钮显示过窄。"""
        if table.columnCount() <= 6:
            return

        table.setColumnWidth(6, self._operation_column_width(table))

    def _clear_checkbox_column_header(self, table: QTableWidget):
        """清空复选框列（第 0 列）的表头文本，避免出现多余的“下载”等字样。"""
        if table.columnCount() <= 0:
            return

        item = table.horizontalHeaderItem(0)
        if item is None:
            item = QTableWidgetItem("")
            table.setHorizontalHeaderItem(0, item)

        item.setText("")

    def _operation_column_width(self, table: QTableWidget | None = None) -> int:
        """根据按钮真实尺寸动态计算操作列宽度。"""
        probe_btn = QPushButton("下载")
        if table is not None:
            probe_btn.setParent(table)
        probe_btn.ensurePolished()
        hint_width = probe_btn.sizeHint().width()
        probe_btn.hide()
        probe_btn.deleteLater()
        return max(148, min(hint_width + 56, 220))

    def _create_download_button(self, table: QTableWidget | None = None) -> QPushButton:
        """创建 macOS 风格蓝色药丸下载按钮。"""
        download_btn = QPushButton("下载")
        download_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        download_btn.setFixedHeight(26)
        download_btn.setMinimumWidth(72)
        download_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return download_btn

    def _create_download_cell_widget(
        self, table: QTableWidget | None = None
    ) -> tuple[QWidget, QPushButton]:
        """创建居中显示的下载按钮单元格。"""
        container = QWidget()
        container.setStyleSheet("background: transparent;")
        container_layout = QHBoxLayout(container)
        container_layout.setContentsMargins(8, 4, 8, 4)
        container_layout.setSpacing(0)
        container_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        download_btn = self._create_download_button(table)
        container_layout.addWidget(download_btn)
        return container, download_btn

    def _fill_song_row(self, row, song, song_list):
        """填充歌曲行数据"""
        # 复选框
        checkbox = QTableWidgetItem()
        checkbox.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        checkbox.setCheckState(Qt.CheckState.Unchecked)
        checkbox.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.result_table.setItem(row, 0, checkbox)

        # 歌曲信息
        song_name = clean_html_tags(song.get("name", "未知歌曲"))
        self.result_table.setItem(row, 1, QTableWidgetItem(song_name))

        # 歌手信息
        singer_names = self._get_singer_names(song.get("singer", []))
        self.result_table.setItem(row, 2, QTableWidgetItem(singer_names))

        # 专辑信息
        album_name = "未知专辑"
        if song.get("album"):
            album_name = clean_html_tags(song["album"].get("name", "未知专辑"))
        self.result_table.setItem(row, 3, QTableWidgetItem(album_name))

        # 时长
        duration = song.get("interval", 0)
        minutes, seconds = divmod(duration, 60)
        self.result_table.setItem(
            row, 4, QTableWidgetItem(f"{minutes:02d}:{seconds:02d}")
        )

        # 可用格式
        available_formats = self._get_available_formats(song)
        self.result_table.setItem(row, 5, QTableWidgetItem(available_formats))

        # 下载按钮
        download_cell, download_btn = self._create_download_cell_widget(
            self.result_table
        )
        download_btn.clicked.connect(
            lambda _, song_index=row: self.download_song(song_list[song_index])
        )
        self.result_table.setCellWidget(row, 6, download_cell)

    def _fill_album_row(self, row, album):
        """填充专辑行数据"""
        # 获取专辑信息，兼容不同的字段名
        album_name = self._get_album_name(album)
        singer_name = self._get_album_singer_name(album)
        public_time = self._get_album_publish_time(album)
        album_mid = self._get_album_mid(album)

        self.result_table.setItem(row, 0, QTableWidgetItem(album_name))
        self.result_table.setItem(row, 1, QTableWidgetItem(singer_name))
        self.result_table.setItem(row, 2, QTableWidgetItem(public_time))

        view_btn = QPushButton("查看歌曲")
        view_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        view_btn.clicked.connect(lambda _, mid=album_mid: self.get_album_songs(mid))
        self.result_table.setCellWidget(row, 3, view_btn)

    def _fill_playlist_row(self, row, playlist):
        """填充歌单行数据"""
        # 获取歌单信息，兼容不同的字段名
        playlist_name = self._get_playlist_name(playlist)
        creator_name = self._get_playlist_creator_name(playlist)
        song_count = self._get_playlist_song_count(playlist)
        playlist_id = self._get_playlist_id(playlist)

        self.result_table.setItem(row, 0, QTableWidgetItem(playlist_name))
        self.result_table.setItem(row, 1, QTableWidgetItem(creator_name))
        self.result_table.setItem(row, 2, QTableWidgetItem(str(song_count)))

        view_btn = QPushButton("查看歌曲")
        view_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        view_btn.clicked.connect(lambda _, pid=int(playlist_id): self.get_playlist(pid))
        self.result_table.setCellWidget(row, 3, view_btn)

    def _get_singer_names(self, singers):
        """获取歌手名称字符串"""
        if isinstance(singers, list):
            names = [
                (
                    clean_html_tags(s.get("name", str(s)))
                    if isinstance(s, dict)
                    else clean_html_tags(str(s))
                )
                for s in singers
            ]
            return ", ".join(names)
        elif isinstance(singers, dict):
            return clean_html_tags(singers.get("name", "未知歌手"))
        return clean_html_tags(str(singers)) if singers else "未知歌手"

    def _get_available_formats(self, song):
        """获取歌曲可用的音频格式"""
        if not song.get("file"):
            return "未知"

        file_info = song["file"]
        available_formats = []

        # 检查各种格式的文件大小，大于0表示可用
        format_map = {
            "size_48aac": "M4A 48k",
            "size_96aac": "M4A 96k",
            "size_192aac": "M4A 192k",
            "size_128mp3": "MP3 128k",
            "size_320mp3": "MP3 320k",
            "size_96ogg": "OGG 96k",
            "size_192ogg": "OGG 192k",
            "size_flac": "FLAC",
        }

        for size_key, format_name in format_map.items():
            if file_info.get(size_key, 0) > 0:
                available_formats.append(format_name)

        # 检查size_new数组中的高品质格式
        size_new = file_info.get("size_new", [])
        if len(size_new) >= 6:
            # size_new数组索引对应: [MASTER, ATMOS_2, ATMOS_51, FLAC, ?, ?]
            if size_new[0] > 0:  # MASTER
                available_formats.append("母带")
            if size_new[1] > 0:  # ATMOS_2
                available_formats.append("全景声")
            if size_new[2] > 0:  # ATMOS_51
                available_formats.append("臻品音质")

        return ", ".join(available_formats) if available_formats else "无可用格式"

    def _check_format_availability(self, song, requested_format):
        """检查指定格式是否可用（含相邻音质兜底）"""
        requested = canonical_quality(requested_format) or requested_format

        if not song.get("file"):
            # 没有 file 信息时无法预判，交由下载器/接口自行兜底尝试
            return True, ""

        file_info = song["file"]

        # 格式映射到对应的 size 字段
        format_size_map = {
            "m4a": "size_192aac",  # 默认使用 192k AAC
            "128": "size_128mp3",
            "320": "size_320mp3",
            "flac": "size_flac",
        }

        def _is_available(fmt: str) -> bool:
            if fmt in {"ATMOS_51", "ATMOS_2", "MASTER"}:
                size_new = file_info.get("size_new", [])
                index_map = {"MASTER": 0, "ATMOS_2": 1, "ATMOS_51": 2}
                idx = index_map.get(fmt)
                return bool(
                    idx is not None and len(size_new) > idx and size_new[idx] > 0
                )

            size_key = format_size_map.get(fmt)
            return bool(size_key and file_info.get(size_key, 0) > 0)

        candidates = best_available_fallback_qualities(requested) or [requested]
        for fmt in candidates:
            if _is_available(fmt):
                return True, ""

        if len(candidates) == 1:
            return False, f"该歌曲不支持{self._get_format_display_name(requested)}格式"

        fallback_names = " / ".join(
            [self._get_format_display_name(c) for c in candidates[1:] if c]
        )
        return (
            False,
            f"该歌曲不支持{self._get_format_display_name(requested)}格式，且其它音质（{fallback_names}）也不可用",
        )

    def _get_format_display_name(self, format_code):
        """获取格式的显示名称"""
        format_names = {
            "m4a": "M4A",
            "128": "MP3 128kbps",
            "320": "MP3 320kbps",
            "flac": "FLAC无损",
            "ATMOS_51": "臻品音质2.0",
            "ATMOS_2": "臻品全景声2.0",
            "MASTER": "臻品母带2.0",
        }
        return format_names.get(format_code, format_code)

    def _format_quality_cell(
        self, quality_requested: str | None, quality_used: str | None
    ) -> str:
        req = canonical_quality(quality_requested or "") or (quality_requested or "")
        used = canonical_quality(quality_used or "") or (quality_used or "")
        if used and req and used != req:
            return f"{self._get_format_display_name(req)} → {self._get_format_display_name(used)}"
        if used:
            return self._get_format_display_name(used)
        if req:
            return self._get_format_display_name(req)
        return ""

    @staticmethod
    def _quality_available_from_file(file_info: dict, quality: str) -> bool:
        q = canonical_quality(quality) or quality
        if not file_info:
            return False

        if q == "m4a":
            return any(
                int(file_info.get(k, 0) or 0) > 0
                for k in ("size_192aac", "size_96aac", "size_48aac")
            )
        if q == "128":
            return int(file_info.get("size_128mp3", 0) or 0) > 0
        if q == "320":
            return int(file_info.get("size_320mp3", 0) or 0) > 0
        if q == "flac":
            return int(file_info.get("size_flac", 0) or 0) > 0

        if q in {"MASTER", "ATMOS_2", "ATMOS_51"}:
            size_new = file_info.get("size_new", []) or []
            idx_map = {"MASTER": 0, "ATMOS_2": 1, "ATMOS_51": 2}
            idx = idx_map.get(q)
            return bool(
                idx is not None and len(size_new) > idx and int(size_new[idx] or 0) > 0
            )

        return False

    def _predict_quality_for_song(
        self, song_info: dict, requested_quality: str
    ) -> str | None:
        requested = canonical_quality(requested_quality) or requested_quality
        file_info = song_info.get("file")
        if not isinstance(file_info, dict):
            return None

        for q in best_available_fallback_qualities(requested):
            if self._quality_available_from_file(file_info, q):
                return canonical_quality(q) or q
        return ""

    def _confirm_quality_plan(
        self, songs: list[dict], requested_quality: str
    ) -> list[tuple[dict, str | None]]:
        requested = canonical_quality(requested_quality) or requested_quality
        planned: list[tuple[dict, str | None]] = []
        replace_lines: list[str] = []
        unknown_lines: list[str] = []
        unavailable_lines: list[str] = []

        for song in songs:
            name = clean_html_tags(song.get("name", "未知歌曲"))
            singer = self._get_singer_names(song.get("singer", []))
            title = f"《{name}》 - {singer}"

            predicted = self._predict_quality_for_song(song, requested)
            if predicted == "":
                unavailable_lines.append(f"{title}: 未发现可用格式（将跳过）")
                continue

            planned.append((song, predicted))
            if predicted is None:
                unknown_lines.append(
                    f"{title}: 无法预判，将在下载时自动选择最高可用音质"
                )
            else:
                pred_c = canonical_quality(predicted) or predicted
                if pred_c != requested:
                    replace_lines.append(
                        f"{title}: {self._get_format_display_name(requested)} → {self._get_format_display_name(pred_c)}"
                    )

        if not planned:
            QMessageBox.warning(self, "提示", "没有可下载的歌曲")
            return []

        if not (replace_lines or unavailable_lines):
            return planned

        lines_preview = []
        lines_preview.extend(replace_lines[:6])
        if len(replace_lines) > 6:
            lines_preview.append(f"... 还有 {len(replace_lines) - 6} 首将自动替换")

        text_parts = [
            f"所选音质：{self._get_format_display_name(requested)}",
            "提示：实际下载音质可能因账号权限进一步降级，以最终结果为准。",
        ]
        if replace_lines:
            text_parts.append(f"将自动替换（{len(replace_lines)} 首）：")
            text_parts.extend(lines_preview or replace_lines[:6])
        if unknown_lines:
            text_parts.append(
                f"无法预判（{len(unknown_lines)} 首）：下载时自动选择最高可用音质"
            )
        if unavailable_lines:
            text_parts.append(f"将跳过（{len(unavailable_lines)} 首）：未发现可用格式")
        text_parts.append("是否继续下载？")

        details = "\n".join(replace_lines + unknown_lines + unavailable_lines)

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("音质提示")
        box.setText("\n".join(text_parts))
        if details:
            box.setDetailedText(details)
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.Yes)
        ret = box.exec()
        if ret != QMessageBox.StandardButton.Yes:
            return []
        return planned

    def _get_album_name(self, album):
        """获取专辑名称"""
        name = (
            album.get("name")
            or album.get("albumName")
            or album.get("album_name")
            or "未知专辑"
        )
        return clean_html_tags(name)

    def _get_album_singer_name(self, album):
        """获取专辑歌手名称"""
        # 优先从singer_list获取
        if album.get("singer_list"):
            names = [
                clean_html_tags(s.get("name", str(s))) for s in album["singer_list"]
            ]
            return ", ".join(names)

        # 其次从singer字段获取
        singer = album.get("singer")
        if isinstance(singer, list):
            names = [
                (
                    clean_html_tags(s.get("name", str(s)))
                    if isinstance(s, dict)
                    else clean_html_tags(str(s))
                )
                for s in singer
            ]
            return ", ".join(names)
        elif isinstance(singer, dict):
            return clean_html_tags(singer.get("name", "未知歌手"))
        elif isinstance(singer, str):
            return clean_html_tags(singer)

        # 最后尝试其他字段
        name = album.get("singerName") or album.get("singer_name") or "未知歌手"
        return clean_html_tags(name)

    def _get_album_publish_time(self, album):
        """获取专辑发行时间"""
        return (
            album.get("publish_date")
            or album.get("publicTime")
            or album.get("public_time")
            or album.get("time")
            or ""
        )

    def _get_album_mid(self, album):
        """获取专辑MID"""
        return (
            album.get("albummid")
            or album.get("albumMID")
            or album.get("album_mid")
            or album.get("mid")
            or ""
        )

    def _get_playlist_name(self, playlist):
        """获取歌单名称"""
        name = (
            playlist.get("dissname")
            or playlist.get("name")
            or playlist.get("title")
            or "未知歌单"
        )
        return clean_html_tags(name)

    def _get_playlist_creator_name(self, playlist):
        """获取歌单创建者名称"""
        # 根据JSON数据结构，创建者信息在nickname字段中
        creator_name = playlist.get("nickname")
        if creator_name:
            return clean_html_tags(creator_name)

        # 备用字段
        creator = playlist.get("creator")
        if isinstance(creator, dict):
            return clean_html_tags(creator.get("name", "未知创建者"))
        elif creator:
            return clean_html_tags(str(creator))
        name = playlist.get("creator_name") or "未知创建者"
        return clean_html_tags(name)

    def _get_playlist_song_count(self, playlist):
        """获取歌单歌曲数量"""
        return (
            playlist.get("songnum")
            or playlist.get("song_count")
            or playlist.get("song_num")
            or playlist.get("total")
            or 0
        )

    def _get_playlist_id(self, playlist):
        """获取歌单ID"""
        return (
            playlist.get("dissid") or playlist.get("id") or playlist.get("disstid") or 0
        )

    def get_album_songs(self, album_mid):
        """获取专辑歌曲"""
        self.current_worker = WorkerThread(
            "get_album_songs", api=self.api, params={"album_mid": album_mid}
        )
        self.current_worker.update_signal.connect(self.handle_worker_update)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.start()

    def display_album_songs(self, album_data):
        """显示专辑歌曲"""
        songs = album_data.get("songList", album_data.get("songs", []))
        self.album_songs = songs

        self._setup_song_table()
        self.result_table.setRowCount(len(songs))

        # 获取专辑名称
        album_name = self._get_current_album_name(album_data)

        # 添加专辑操作按钮
        self._setup_album_action_buttons(songs)

        # 填充歌曲列表
        for i, song in enumerate(songs):
            self._fill_album_song_row(i, song, album_name, songs)

    def display_playlist_songs(self, playlist_data):
        """显示歌单歌曲"""
        songs = playlist_data.get("songs", playlist_data.get("songList", []))

        if not songs:
            QMessageBox.warning(self, "提示", "该歌单没有歌曲或获取失败")
            return

        self.playlist_songs = songs

        self._setup_song_table()
        self.result_table.setRowCount(len(songs))

        # 填充歌曲列表
        for i, song in enumerate(songs):
            self._fill_song_row(i, song, songs)

    def _get_current_album_name(self, album_data):
        """获取当前专辑名称"""
        # 尝试从album_data中获取
        if album_data.get("album_name"):
            return clean_html_tags(album_data["album_name"])

        # 从搜索结果中查找匹配的专辑
        album_mid = album_data.get("albumMid") or album_data.get("album_mid")
        if album_mid and hasattr(self, "search_results"):
            for album in self.search_results:
                if self._get_album_mid(album) == album_mid:
                    return self._get_album_name(album)

        return "未知专辑"

    def _setup_album_action_buttons(self, songs):
        """设置专辑操作按钮"""
        # 创建按钮布局
        album_download_layout = QHBoxLayout()

        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.clicked.connect(self.select_all_songs)

        self.batch_download_btn = QPushButton("批量下载选中歌曲")
        self.batch_download_btn.clicked.connect(self.batch_download)

        self.download_album_btn = QPushButton("下载专辑所有歌曲")
        self.download_album_btn.clicked.connect(lambda: self.batch_download(songs))

        album_download_layout.addWidget(self.select_all_btn)
        album_download_layout.addWidget(self.batch_download_btn)
        album_download_layout.addWidget(self.download_album_btn)
        album_download_layout.addStretch()

        # 添加到搜索标签页布局
        self._add_action_layout_to_search_tab(album_download_layout)

    def _add_action_layout_to_search_tab(self, new_layout):
        """将操作按钮布局添加到搜索标签页"""
        layout = self.search_tab.layout()
        if layout.count() > 1:
            # 移除原有的批量下载布局
            old_layout_item = layout.itemAt(1)
            if old_layout_item and old_layout_item.layout():
                old_layout = old_layout_item.layout()
                self._clear_layout(old_layout)
                layout.removeItem(old_layout_item)

        # 添加新布局
        layout.addLayout(new_layout)

    def _clear_layout(self, layout):
        """清理布局中的所有控件"""
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()

    def _fill_album_song_row(self, row, song, album_name, song_list):
        """填充专辑歌曲行数据"""
        # 复选框
        checkbox = QTableWidgetItem()
        checkbox.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        checkbox.setCheckState(Qt.CheckState.Unchecked)
        checkbox.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.result_table.setItem(row, 0, checkbox)

        # 歌曲信息
        song_name = clean_html_tags(song.get("name", "未知歌曲"))
        self.result_table.setItem(row, 1, QTableWidgetItem(song_name))

        # 歌手信息
        singer_names = self._get_singer_names(song.get("singer", []))
        self.result_table.setItem(row, 2, QTableWidgetItem(singer_names))

        # 专辑信息
        self.result_table.setItem(row, 3, QTableWidgetItem(album_name))

        # 时长
        duration = song.get("interval", 0)
        minutes, seconds = divmod(duration, 60)
        self.result_table.setItem(
            row, 4, QTableWidgetItem(f"{minutes:02d}:{seconds:02d}")
        )

        # 可用格式
        available_formats = self._get_available_formats(song)
        self.result_table.setItem(row, 5, QTableWidgetItem(available_formats))

        # 下载按钮
        download_cell, download_btn = self._create_download_cell_widget(
            self.result_table
        )
        download_btn.clicked.connect(
            lambda _, song_index=row: self.download_song(song_list[song_index])
        )
        self.result_table.setCellWidget(row, 6, download_cell)

    def get_playlist(self, disstid: int):
        """获取歌单歌曲"""
        self.current_worker = WorkerThread(
            "get_playlist", api=self.api, params={"disstid": disstid}
        )
        self.current_worker.update_signal.connect(self.handle_worker_update)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.start()

    def download_song(self, song_info):
        """下载单首歌曲"""
        filetype = self.get_selected_quality()

        planned = self._confirm_quality_plan([song_info], filetype)
        if not planned:
            return
        _, predicted_quality = planned[0]

        # 使用用户设置的下载路径
        download_dir = Path(self.download_path)

        # 切换到下载进度标签页
        self.tabs.setCurrentWidget(self.download_tab)

        # 添加下载记录
        row = self.download_table.rowCount()
        self.download_table.setRowCount(row + 1)

        self.download_table.setItem(row, 0, QTableWidgetItem(song_info["name"]))
        self.download_table.setItem(
            row,
            1,
            QTableWidgetItem(self._get_singer_names(song_info.get("singer", []))),
        )
        self.download_table.setItem(
            row,
            2,
            QTableWidgetItem(self._format_quality_cell(filetype, predicted_quality)),
        )
        self.download_table.setCellWidget(row, 3, self._create_table_progress_bar())
        self.download_table.setItem(row, 4, QTableWidgetItem("正在下载..."))
        self.download_table.setItem(row, 5, QTableWidgetItem(""))

        # 启动下载线程
        self.current_worker = WorkerThread(
            "download_song",
            downloader=self.downloader,
            params={
                "song_info": song_info,
                "filetype": filetype,
                "download_dir": download_dir,
            },
        )
        self.current_worker.update_signal.connect(self.handle_worker_update)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.start()

    def select_all_songs(self):
        """全选/取消全选歌曲"""
        if self.result_table.rowCount() == 0:
            return

        # 检查当前是否已经全选
        all_checked = True
        for row in range(self.result_table.rowCount()):
            item = self.result_table.item(row, 0)
            if item and item.checkState() != Qt.CheckState.Checked:
                all_checked = False
                break

        # 设置新的状态
        new_state = Qt.CheckState.Unchecked if all_checked else Qt.CheckState.Checked

        # 更新所有复选框状态
        for row in range(self.result_table.rowCount()):
            item = self.result_table.item(row, 0)
            if item:
                item.setCheckState(new_state)

        # 刷新表格视图
        self.result_table.update()

    def batch_download(self, songs=None):
        """批量下载选中的歌曲或指定的歌曲列表"""
        selected_songs = []

        # 获取表格中当前显示的歌曲
        if songs:
            # 如果提供了歌曲列表，直接使用
            selected_songs = songs
        else:
            # 否则，按原来的逻辑查找选中的歌曲
            current_songs = []
            search_type = self.search_type_combo.currentIndex()

            if search_type == 0:  # 单曲搜索
                current_songs = self.search_results
            elif search_type == 1 and self.album_songs:  # 专辑歌曲
                current_songs = self.album_songs
            elif search_type == 2 and self.playlist_songs:  # 歌单歌曲
                current_songs = self.playlist_songs

            # 收集选中的歌曲
            for row in range(self.result_table.rowCount()):
                item = self.result_table.item(row, 0)
                if (
                    item
                    and item.checkState() == Qt.CheckState.Checked
                    and row < len(current_songs)
                ):
                    selected_songs.append(current_songs[row])

        if not selected_songs:
            QMessageBox.warning(self, "提示", "请选择要下载的歌曲")
            return

        filetype = self.get_selected_quality()
        planned = self._confirm_quality_plan(selected_songs, filetype)
        if not planned:
            return

        # 切换到下载进度标签页
        self.tabs.setCurrentWidget(self.download_tab)

        # 重置进度条
        self.progress_bar.setValue(0)

        # 添加下载记录
        start_row = self.download_table.rowCount()
        self.download_table.setRowCount(start_row + len(planned))

        for i, (song, predicted_quality) in enumerate(planned):
            row = start_row + i
            self.download_table.setItem(row, 0, QTableWidgetItem(song["name"]))
            self.download_table.setItem(
                row, 1, QTableWidgetItem(self._get_singer_names(song.get("singer", [])))
            )
            self.download_table.setItem(
                row,
                2,
                QTableWidgetItem(
                    self._format_quality_cell(filetype, predicted_quality)
                ),
            )
            self.download_table.setCellWidget(row, 3, self._create_table_progress_bar())
            self.download_table.setItem(row, 4, QTableWidgetItem("等待下载..."))
            self.download_table.setItem(row, 5, QTableWidgetItem(""))
            self._add_download_delete_button(row)

        # 使用用户设置的下载路径
        download_dir = Path(self.download_path)

        # 启动批量下载线程
        selected_songs = [song for song, _ in planned]
        self.current_worker = WorkerThread(
            "download_multiple",
            downloader=self.downloader,
            params={
                "songs": selected_songs,
                "filetype": filetype,
                "download_dir": download_dir,
                "concurrency": self.get_concurrent_downloads(),
            },
        )
        self.current_worker.update_signal.connect(self.handle_worker_update)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.progress_signal.connect(self.handle_progress_update)
        self.current_worker.start()

    def _create_table_progress_bar(self):
        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setValue(0)
        bar.setTextVisible(False)
        bar.setFixedHeight(12)
        bar.setObjectName("tableProgress")
        return bar

    def _add_download_delete_button(self, row: int):
        """为下载记录行添加删除按钮。"""
        container = QWidget()
        container.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(container)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(0)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        del_btn = QPushButton("删除")
        del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        del_btn.setFixedHeight(24)
        del_btn.setMinimumWidth(52)
        del_btn.clicked.connect(lambda _, r=row: self._remove_download_row(r))
        layout.addWidget(del_btn)
        self.download_table.setCellWidget(row, 6, container)

    def _remove_download_row(self, row: int):
        """删除指定的下载记录行。"""
        if 0 <= row < self.download_table.rowCount():
            self.download_table.removeRow(row)
            # 重新绑定剩余行的删除按钮（行号已变）
            for r in range(self.download_table.rowCount()):
                self._add_download_delete_button(r)

    def clear_completed_downloads(self):
        """清除已完成（下载成功/下载失败）的下载记录。"""
        rows_to_remove = []
        for row in range(self.download_table.rowCount()):
            status_item = self.download_table.item(row, 4)
            if status_item and status_item.text() in ("下载成功", "下载失败"):
                rows_to_remove.append(row)
        # 从后往前删除，避免行号偏移
        for row in reversed(rows_to_remove):
            self.download_table.removeRow(row)
        # 重新绑定删除按钮
        for r in range(self.download_table.rowCount()):
            self._add_download_delete_button(r)

    def clear_all_downloads(self):
        """清除全部下载记录并重置进度条。"""
        self.download_table.setRowCount(0)
        self.progress_bar.setValue(0)

    def _get_download_progress_bar(self, row: int) -> QProgressBar:
        bar = self.download_table.cellWidget(row, 3)
        if not isinstance(bar, QProgressBar):
            bar = self._create_table_progress_bar()
            self.download_table.setCellWidget(row, 3, bar)
        return bar

    def _append_download_error(self, song_name: str, singer: str, message: str) -> None:
        if not hasattr(self, "log_table") or self.log_table is None:
            return
        row = self.log_table.rowCount()
        self.log_table.setRowCount(row + 1)
        self.log_table.setItem(
            row, 0, QTableWidgetItem(datetime.now().strftime("%H:%M:%S"))
        )
        display_name = f"{song_name} - {singer}".strip(" -")
        self.log_table.setItem(row, 1, QTableWidgetItem(display_name))
        self.log_table.setItem(row, 2, QTableWidgetItem(message))

    def update_download_record(self, data):
        """更新下载记录"""
        for row in range(self.download_table.rowCount()):
            song_name_item = self.download_table.item(row, 0)
            singer_item = self.download_table.item(row, 1)
            status_item = self.download_table.item(row, 4)

            if (
                song_name_item
                and song_name_item.text() == data["song_name"]
                and singer_item
                and singer_item.text() == data.get("singer", "")
                and status_item
                and status_item.text() in ["正在下载...", "等待下载..."]
            ):

                progress_bar = self._get_download_progress_bar(row)
                # 更新状态和路径
                if data["success"]:
                    self.download_table.setItem(row, 4, QTableWidgetItem("下载成功"))
                    self.download_table.setItem(row, 5, QTableWidgetItem(data["path"]))
                    progress_bar.setValue(100)
                else:
                    self.download_table.setItem(row, 4, QTableWidgetItem("下载失败"))
                    progress_bar.setValue(0)
                    self._append_download_error(
                        data.get("song_name", ""),
                        data.get("singer", ""),
                        "下载失败",
                    )
                    QMessageBox.warning(
                        self,
                        "下载失败",
                        f"{data.get('song_name', '')} - {data.get('singer', '')}",
                    )

                quality_requested = data.get("quality_requested")
                quality_used = data.get("quality_used")
                if quality_used:
                    self.download_table.setItem(
                        row,
                        2,
                        QTableWidgetItem(
                            self._format_quality_cell(quality_requested, quality_used)
                        ),
                    )

                break

    def update_download_progress(self, data):
        """更新批量下载进度"""
        # 更新进度条
        progress = int(data["current"] / data["total"] * 100)
        self.progress_bar.setValue(progress)

        # 更新下载记录
        for row in range(self.download_table.rowCount()):
            song_name_item = self.download_table.item(row, 0)
            singer_item = self.download_table.item(row, 1)
            status_item = self.download_table.item(row, 4)

            if (
                song_name_item
                and song_name_item.text() == data["song_name"]
                and singer_item
                and singer_item.text() == data.get("singer", "")
                and status_item
                and status_item.text() in ["等待下载...", "正在下载..."]
            ):

                progress_bar = self._get_download_progress_bar(row)
                # 更新状态和路径
                if data["success"]:
                    self.download_table.setItem(row, 4, QTableWidgetItem("下载成功"))
                    self.download_table.setItem(row, 5, QTableWidgetItem(data["path"]))
                    progress_bar.setValue(100)
                else:
                    self.download_table.setItem(row, 4, QTableWidgetItem("下载失败"))
                    progress_bar.setValue(0)
                    self._append_download_error(
                        data.get("song_name", ""),
                        data.get("singer", ""),
                        "下载失败",
                    )
                    QMessageBox.warning(
                        self,
                        "下载失败",
                        f"{data.get('song_name', '')} - {data.get('singer', '')}",
                    )

                quality_requested = data.get("quality_requested")
                quality_used = data.get("quality_used")
                if quality_used:
                    self.download_table.setItem(
                        row,
                        2,
                        QTableWidgetItem(
                            self._format_quality_cell(quality_requested, quality_used)
                        ),
                    )

                break

    def update_download_file_progress(self, data):
        """更新单首歌曲下载进度"""
        song_name = data.get("song_name", "")
        singer = data.get("singer", "")
        percent = int(data.get("percent", 0))

        for row in range(self.download_table.rowCount()):
            song_name_item = self.download_table.item(row, 0)
            singer_item = self.download_table.item(row, 1)
            status_item = self.download_table.item(row, 4)

            if (
                song_name_item
                and song_name_item.text() == song_name
                and singer_item
                and singer_item.text() == singer
            ):
                progress_bar = self._get_download_progress_bar(row)
                progress_bar.setValue(max(0, min(percent, 100)))
                if status_item and status_item.text() == "等待下载...":
                    self.download_table.setItem(row, 4, QTableWidgetItem("正在下载..."))
                break

    def browse_path(self):
        """浏览并选择下载保存路径"""
        dir_path = QFileDialog.getExistingDirectory(
            self, "选择下载保存位置", self.download_path
        )
        if dir_path:
            self.download_path = dir_path
            self.path_input.setText(dir_path)
            self.save_config()  # 保存配置

    def load_config(self):
        """加载配置文件"""
        try:
            # 确保配置目录存在
            self.config_dir.mkdir(parents=True, exist_ok=True)

            if self.config_file.exists():
                with open(self.config_file, "r", encoding="utf-8") as f:
                    config = json.loads(f.read())
                    # 只读取需要的配置，不影响其他配置
                    self.download_path = config.get(
                        "download_path", str(Path.home() / "Downloads")
                    )
                    self._saved_quality = config.get("quality", "320")
                    try:
                        self.concurrent_downloads = int(
                            config.get(
                                "concurrent_downloads", self.concurrent_downloads
                            )
                        )
                    except Exception:
                        self.concurrent_downloads = int(self.concurrent_downloads or 4)
        except Exception as e:
            logger.warning(f"加载配置文件失败: {e}")

    def save_config(self):
        """保存配置文件"""
        try:
            # 首先读取现有配置
            existing_config = {}
            if self.config_file.exists():
                with open(self.config_file, "r", encoding="utf-8") as f:
                    existing_config = json.loads(f.read())

            # 更新需要保存的配置项
            existing_config.update(
                {
                    "download_path": self.download_path,
                    "quality": self.get_selected_quality(),
                    "concurrent_downloads": self.get_concurrent_downloads(),
                }
            )

            # 保存完整配置
            with open(self.config_file, "w", encoding="utf-8") as f:
                json.dump(existing_config, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"保存配置文件失败: {e}")

    async def search_song_for_download(self, song_name, singer_name):
        """搜索单首歌曲用于下载"""
        query = f"{song_name} {singer_name}"
        result = await self.api.search(query, 1, 1)  # 限制为1个结果  # 页码
        if result and result.get("songs") and len(result["songs"]) > 0:
            return result["songs"][0]
        return None

    def _get_active_playlist_source(self):
        if hasattr(self, "tabs") and hasattr(self, "daily_tab"):
            if self.tabs.currentWidget() == self.daily_tab:
                return "daily"
        return "link"

    def _get_playlist_table(self, source):
        if source == "daily":
            return self.daily_table
        return self.playlist_link_table

    def _get_playlist_info_label(self, source):
        if source == "daily":
            return getattr(self, "daily_info_label", None)
        return getattr(self, "playlist_info_label", None)

    def _get_playlist_songs_attr(self, source):
        return "daily_songs" if source == "daily" else "playlist_link_songs"

    def _get_playlist_original_songs_attr(self, source):
        return (
            "daily_original_songs"
            if source == "daily"
            else "playlist_link_original_songs"
        )

    def _get_playlist_songs(self, source):
        return getattr(self, self._get_playlist_songs_attr(source), None)

    def _set_playlist_songs(self, source, songs):
        setattr(self, self._get_playlist_songs_attr(source), songs)

    def _get_playlist_original_songs(self, source):
        return getattr(self, self._get_playlist_original_songs_attr(source), None)

    def _set_playlist_original_songs(self, source, songs):
        setattr(self, self._get_playlist_original_songs_attr(source), songs)

    def get_playlist_from_link(self):
        """从链接获取歌单"""
        self._auto_download_after_playlist_fetch = False
        self._last_playlist_source = "link"
        self._active_playlist_fetch_source = "link"

        link = self.playlist_link_input.text().strip()
        if not link:
            QMessageBox.warning(self, "提示", "请输入歌单链接")
            return

        self.get_playlist_btn.setEnabled(False)
        label = self._get_playlist_info_label("link")
        if label is not None:
            label.setText("歌单信息: 正在获取歌单...")
        if hasattr(self, "get_daily_btn"):
            self.get_daily_btn.setEnabled(False)
        if hasattr(self, "download_daily_btn"):
            self.download_daily_btn.setEnabled(False)

        # 启动线程获取歌单
        self.current_worker = WorkerThread(
            "get_playlist_from_link", api=self.api, params={"url": link}
        )
        self.current_worker.update_signal.connect(self.handle_playlist_link_result)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.start()

    def _start_daily_recommendations(self, *, auto_download: bool):
        """获取每日推荐（可选：获取后自动下载全部）"""
        self._auto_download_after_playlist_fetch = auto_download
        self._last_playlist_source = "daily"
        self._active_playlist_fetch_source = "daily"

        self.get_playlist_btn.setEnabled(False)
        if hasattr(self, "get_daily_btn"):
            self.get_daily_btn.setEnabled(False)
        if hasattr(self, "download_daily_btn"):
            self.download_daily_btn.setEnabled(False)

        label = self._get_playlist_info_label("daily")
        if label is not None:
            label.setText("每日推荐: 正在获取...")

        fallback_url = ""
        if hasattr(self, "playlist_link_input"):
            fallback_url = self.playlist_link_input.text().strip()

        self.current_worker = WorkerThread(
            "get_daily_recommendations",
            api=self.api,
            params={"fallback_url": fallback_url},
        )
        self.current_worker.update_signal.connect(self.handle_playlist_link_result)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.start()

    def fetch_daily_recommendations(self):
        """获取每日推荐（仅加载列表）"""
        self._start_daily_recommendations(auto_download=False)

    def download_daily_recommendations(self):
        """一键下载每日推荐（获取列表后自动全选并下载）"""
        self._start_daily_recommendations(auto_download=True)

    @Slot(dict)
    def handle_playlist_link_result(self, data):
        """处理歌单链接获取结果"""
        if data["type"] != "playlist_link_result":
            return

        playlist_data = data["data"]
        source = getattr(self, "_active_playlist_fetch_source", "") or getattr(
            self, "_last_playlist_source", "link"
        )
        if playlist_data["code"] != 1:
            error_text = playlist_data.get("error", "未知错误")
            title = "每日推荐" if source == "daily" else "歌单信息"
            label = self._get_playlist_info_label(source)
            if label is not None:
                label.setText(f"{title}: 获取失败 - {error_text}")
            logger.warning(f"{title}获取失败: {error_text}")
            self.get_playlist_btn.setEnabled(True)
            if hasattr(self, "get_daily_btn"):
                self.get_daily_btn.setEnabled(True)
            if hasattr(self, "download_daily_btn"):
                self.download_daily_btn.setEnabled(True)
            return

        # 更新歌单/每日推荐信息标签
        playlist_name = clean_html_tags(playlist_data["data"]["name"])
        songs_count = playlist_data["data"]["songs_count"]
        info_label = self._get_playlist_info_label(source)
        if info_label is not None:
            title = "每日推荐" if source == "daily" else "歌单信息"
            info_label.setText(f"{title}: {playlist_name} (共{songs_count}首歌曲)")

        songs = playlist_data["data"].get("songs", [])
        if songs and isinstance(songs, list) and isinstance(songs[0], dict):
            # 直接拿到歌曲详细信息（包含 mid / file 等），无需二次搜索
            self._set_playlist_songs(source, songs)
            self._render_playlist_link_songs(source)

            # 若是“一键下载每日推荐”，则自动触发下载
            if (
                self._auto_download_after_playlist_fetch
                and self._last_playlist_source == "daily"
            ):
                self._auto_download_after_playlist_fetch = False
                self.download_all_from_link(source="daily")

            self.get_playlist_btn.setEnabled(True)
            if hasattr(self, "get_daily_btn"):
                self.get_daily_btn.setEnabled(True)
            if hasattr(self, "download_daily_btn"):
                self.download_daily_btn.setEnabled(True)
        else:
            # 兜底：只有 “歌名 - 歌手” 字符串时，再走搜索补全流程
            self._set_playlist_original_songs(source, songs)
            self.search_playlist_songs_details(source)

    def _render_playlist_link_songs(self, source=None):
        """渲染歌单链接获取到的歌曲列表（已包含详细信息）"""
        source = source or self._get_active_playlist_source()
        songs = self._get_playlist_songs(source)
        table = self._get_playlist_table(source)
        if not songs:
            table.clearContents()
            table.setRowCount(0)
            return

        table.clearContents()
        table.setRowCount(len(songs))

        for i, song_info in enumerate(songs):
            # 复选框
            checkbox = QTableWidgetItem()
            checkbox.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
            )
            checkbox.setCheckState(Qt.CheckState.Unchecked)
            checkbox.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            table.setItem(i, 0, checkbox)

            # 歌曲信息
            table.setItem(i, 1, QTableWidgetItem(song_info.get("name", "")))
            singers = song_info.get("singer", []) or []
            singer_text = (
                ", ".join([s.get("name", "") for s in singers if isinstance(s, dict)])
                if isinstance(singers, list)
                else ""
            )
            table.setItem(i, 2, QTableWidgetItem(singer_text))
            album_name = ""
            if isinstance(song_info.get("album"), dict):
                album_name = song_info["album"].get("name", "")
            table.setItem(i, 3, QTableWidgetItem(album_name))

            # 时长
            duration = song_info.get("interval", 0) or 0
            minutes, seconds = divmod(int(duration), 60)
            table.setItem(i, 4, QTableWidgetItem(f"{minutes:02d}:{seconds:02d}"))

            # 可用格式
            available_formats = self._get_available_formats(song_info)
            table.setItem(i, 5, QTableWidgetItem(available_formats))

            # 下载按钮
            download_cell, download_btn = self._create_download_cell_widget(table)
            download_btn.clicked.connect(
                lambda _, song_index=i, song_source=source: self.download_playlist_link_song(
                    song_index, song_source
                )
            )
            table.setCellWidget(i, 6, download_cell)

    def search_playlist_songs_details(self, source=None):
        """搜索歌单中的歌曲详细信息"""
        source = source or self._get_active_playlist_source()
        original_songs = self._get_playlist_original_songs(source)
        if not original_songs:
            return

        # 清空并准备表格
        table = self._get_playlist_table(source)
        table.clearContents()
        table.setRowCount(len(original_songs))

        # 初始化歌单歌曲详细信息存储
        self._set_playlist_songs(source, [None] * len(original_songs))

        # 设置所有行为"获取详细信息中..."状态
        for i in range(len(original_songs)):
            # 在第一个单元格显示搜索状态
            status_item = QTableWidgetItem("获取详细信息中...")
            status_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            table.setItem(i, 1, status_item)
            table.setSpan(i, 1, 1, 5)  # 横向合并单元格

        # 禁用获取歌单按钮
        if source == "daily":
            if hasattr(self, "get_daily_btn"):
                self.get_daily_btn.setEnabled(False)
        else:
            self.get_playlist_btn.setEnabled(False)
        self._active_playlist_fetch_source = source

        # 启动批量搜索线程
        self.current_worker = WorkerThread(
            "search_playlist_link_songs_one_by_one",
            api=self.api,
            params={"songs": original_songs},
        )
        self.current_worker.update_signal.connect(self.handle_single_song_search_result)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.progress_signal.connect(self.handle_progress_update)
        self.current_worker.start()

    @Slot(dict)
    def handle_single_song_search_result(self, data):
        """处理单首歌曲搜索结果"""
        if data["type"] != "single_song_search_result":
            return

        source = getattr(self, "_active_playlist_fetch_source", "") or getattr(
            self, "_last_playlist_source", "link"
        )
        table = self._get_playlist_table(source)

        index = data["index"]
        song_info = data["song_info"]
        total_count = data["total"]

        # 保存搜索结果到列表中
        songs = self._get_playlist_songs(source)
        if songs is None:
            return
        songs[index] = song_info

        # 由于是并发执行，不再使用current_count作为进度
        # 而是使用已完成的搜索数量计算进度
        completed_count = sum(1 for s in songs if s is not None)
        self.progress_bar.setValue(int(completed_count / total_count * 100))

        # 移除行合并
        table.setSpan(index, 1, 1, 1)

        if song_info:
            # 复选框
            checkbox = QTableWidgetItem()
            checkbox.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
            )
            checkbox.setCheckState(Qt.CheckState.Unchecked)
            checkbox.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            table.setItem(index, 0, checkbox)

            # 歌曲信息
            table.setItem(index, 1, QTableWidgetItem(song_info["name"]))
            table.setItem(
                index,
                2,
                QTableWidgetItem(", ".join([s["name"] for s in song_info["singer"]])),
            )
            table.setItem(index, 3, QTableWidgetItem(song_info["album"]["name"]))

            # 时长
            duration = song_info.get("interval", 0)
            minutes, seconds = divmod(duration, 60)
            table.setItem(index, 4, QTableWidgetItem(f"{minutes:02d}:{seconds:02d}"))

            # 可用格式
            available_formats = self._get_available_formats(song_info)
            table.setItem(index, 5, QTableWidgetItem(available_formats))

            # 下载按钮
            download_cell, download_btn = self._create_download_cell_widget(table)
            download_btn.clicked.connect(
                lambda _, song_index=index, song_source=source: self.download_playlist_link_song(
                    song_index, song_source
                )
            )
            table.setCellWidget(index, 6, download_cell)
        else:
            # 搜索失败时显示"未找到"
            table.setItem(index, 1, QTableWidgetItem("未找到"))

        # 如果所有歌曲都已搜索完成，启用获取歌单按钮
        if completed_count == total_count:
            if source == "daily":
                if hasattr(self, "get_daily_btn"):
                    self.get_daily_btn.setEnabled(True)
                if hasattr(self, "download_daily_btn"):
                    self.download_daily_btn.setEnabled(True)
            else:
                self.get_playlist_btn.setEnabled(True)

    def download_playlist_link_song(self, song_index, source=None):
        """下载单首歌曲（从歌单链接）- 使用已搜索到的详细信息"""
        source = source or self._get_active_playlist_source()
        songs = self._get_playlist_songs(source)
        if not songs or song_index >= len(songs):
            return

        song_info = songs[song_index]
        if not song_info:
            QMessageBox.warning(self, "提示", "无法下载，搜索失败")
            return

        filetype = self.get_selected_quality()
        planned = self._confirm_quality_plan([song_info], filetype)
        if not planned:
            return
        _, predicted_quality = planned[0]

        download_dir = self._get_playlist_tab_download_dir(source)

        # 切换到下载进度标签页
        self.tabs.setCurrentWidget(self.download_tab)

        # 添加下载记录
        row = self.download_table.rowCount()
        self.download_table.setRowCount(row + 1)

        self.download_table.setItem(row, 0, QTableWidgetItem(song_info["name"]))
        self.download_table.setItem(
            row,
            1,
            QTableWidgetItem(self._get_singer_names(song_info.get("singer", []))),
        )
        self.download_table.setItem(
            row,
            2,
            QTableWidgetItem(self._format_quality_cell(filetype, predicted_quality)),
        )
        self.download_table.setCellWidget(row, 3, self._create_table_progress_bar())
        self.download_table.setItem(row, 4, QTableWidgetItem("正在下载..."))
        self.download_table.setItem(row, 5, QTableWidgetItem(""))

        # 启动下载线程
        self.current_worker = WorkerThread(
            "download_song",
            downloader=self.downloader,
            params={
                "song_info": song_info,
                "filetype": filetype,
                "download_dir": download_dir,
            },
        )
        self.current_worker.update_signal.connect(self.handle_worker_update)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.start()

    def batch_download_from_link(self, source=None, *, songs_override=None):
        """批量下载选中的歌曲（从歌单链接）"""
        source = source or self._get_active_playlist_source()
        songs = self._get_playlist_songs(source)
        table = self._get_playlist_table(source)
        if not songs:
            msg = "请先获取每日推荐" if source == "daily" else "请先获取歌单"
            QMessageBox.warning(self, "提示", msg)
            return

        if songs_override is not None:
            selected_songs = [song for song in songs_override if song]
        else:
            selected_songs = []
            for row in range(table.rowCount()):
                item = table.item(row, 0)
                if item and item.checkState() == Qt.CheckState.Checked:
                    song_info = songs[row]
                    if song_info:  # 确保搜索成功
                        selected_songs.append(song_info)

        if not selected_songs:
            QMessageBox.warning(self, "提示", "请选择要下载的歌曲")
            return

        filetype = self.get_selected_quality()
        planned = self._confirm_quality_plan(selected_songs, filetype)
        if not planned:
            return

        # 切换到下载进度标签页
        self.tabs.setCurrentWidget(self.download_tab)

        # 重置进度条
        self.progress_bar.setValue(0)

        # 添加下载记录
        start_row = self.download_table.rowCount()
        self.download_table.setRowCount(start_row + len(planned))

        for i, (song, predicted_quality) in enumerate(planned):
            row = start_row + i
            self.download_table.setItem(row, 0, QTableWidgetItem(song["name"]))
            self.download_table.setItem(
                row, 1, QTableWidgetItem(self._get_singer_names(song.get("singer", [])))
            )
            self.download_table.setItem(
                row,
                2,
                QTableWidgetItem(
                    self._format_quality_cell(filetype, predicted_quality)
                ),
            )
            self.download_table.setCellWidget(row, 3, self._create_table_progress_bar())
            self.download_table.setItem(row, 4, QTableWidgetItem("等待下载..."))
            self.download_table.setItem(row, 5, QTableWidgetItem(""))
            self._add_download_delete_button(row)

        # 启动批量下载线程
        download_dir = self._get_playlist_tab_download_dir(source)
        selected_songs = [song for song, _ in planned]

        self.current_worker = WorkerThread(
            "download_multiple",
            downloader=self.downloader,
            params={
                "songs": selected_songs,
                "filetype": filetype,
                "download_dir": download_dir,
                "concurrency": self.get_concurrent_downloads(),
            },
        )
        self.current_worker.update_signal.connect(self.handle_worker_update)
        self.current_worker.error_signal.connect(self.handle_worker_error)
        self.current_worker.progress_signal.connect(self.handle_progress_update)
        self.current_worker.start()

    def download_all_from_link(self, source=None):
        """一键下载歌单链接中的全部歌曲"""
        source = source or self._get_active_playlist_source()
        songs = self._get_playlist_songs(source)
        table = self._get_playlist_table(source)
        if table.rowCount() == 0 or not songs:
            msg = "请先获取每日推荐" if source == "daily" else "请先获取歌单"
            QMessageBox.warning(self, "提示", msg)
            return

        if source == "daily":
            self.batch_download_from_link(source, songs_override=songs)
            return

        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item:
                item.setCheckState(Qt.CheckState.Checked)

        self.batch_download_from_link(source)

    def select_all_playlist_link_songs(self, source=None):
        """全选/取消全选歌单链接中的歌曲"""
        source = source or self._get_active_playlist_source()
        table = self._get_playlist_table(source)
        if table.rowCount() == 0:
            return

        # 检查当前是否已经全选
        all_checked = True
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item and item.checkState() != Qt.CheckState.Checked:
                all_checked = False
                break

        # 设置新的状态
        new_state = Qt.CheckState.Unchecked if all_checked else Qt.CheckState.Checked

        # 更新所有复选框状态
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item:
                item.setCheckState(new_state)

        # 刷新表格视图
        table.update()

    def create_menu_bar(self):
        """创建菜单栏"""
        menubar = self.menuBar()

        # 账户菜单
        account_menu = menubar.addMenu("账户")

        # 登录动作
        login_action = account_menu.addAction("登录")
        login_action.triggered.connect(self.show_login_dialog)

        # 登出动作
        logout_action = account_menu.addAction("登出")
        logout_action.triggered.connect(self.logout)

        # 用户信息动作
        user_info_action = account_menu.addAction("用户信息")
        user_info_action.triggered.connect(self.show_user_info)

        account_menu.addSeparator()

        # API设置动作
        api_settings_action = account_menu.addAction("API设置")
        api_settings_action.triggered.connect(self.show_api_settings)

        # 帮助菜单
        help_menu = menubar.addMenu("帮助")

        about_action = help_menu.addAction("关于")
        about_action.triggered.connect(self.show_about)

        # 更新菜单状态
        asyncio.run(self.update_menu_status())

    async def update_menu_status(self):
        """更新菜单状态"""
        # 检查是否支持登录功能
        has_login_support = hasattr(self.api, "is_logged_in")

        # 这里可以根据登录状态更新菜单项的可用性
        if has_login_support:
            try:
                is_logged_in = await self.api.is_logged_in()
                # 可以根据登录状态启用/禁用相关菜单项
                logger.info(f"登录状态: {'已登录' if is_logged_in else '未登录'}")
            except Exception as e:
                logger.warning(f"检查登录状态时出错: {e}")
                is_logged_in = False

    def show_login_dialog(self):
        """显示登录对话框"""
        try:
            from ui.login_dialog import LoginDialog

            # 检查是否支持登录功能
            if not hasattr(self.api, "login_with_qr"):
                QMessageBox.information(
                    self, "提示", "当前API不支持登录功能。\n请在API设置中启用新版API。"
                )
                return

            dialog = LoginDialog(self.api, self)
            if dialog.exec() == dialog.DialogCode.Accepted:
                user_info = dialog.get_user_info()
                if user_info.get("logged_in"):
                    QMessageBox.information(
                        self,
                        "登录成功",
                        f"欢迎! 用户ID: {user_info.get('musicid', 'Unknown')}",
                    )
                    # 登录后更新菜单状态
                    asyncio.run(self.update_menu_status())

        except ImportError as e:
            QMessageBox.warning(
                self, "错误", f"无法加载登录对话框: {str(e)}\n请确保已安装相关依赖。"
            )
        except Exception as e:
            QMessageBox.critical(self, "错误", f"登录过程中发生错误: {str(e)}")

    def logout(self):
        """登出"""
        try:
            if hasattr(self.api, "logout"):
                self.api.logout()
                QMessageBox.information(self, "提示", "已成功登出")
                # 登出后更新菜单状态
                asyncio.run(self.update_menu_status())
            else:
                QMessageBox.information(self, "提示", "当前API不支持登出功能")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"登出失败: {str(e)}")

    def show_user_info(self):
        """显示用户信息"""
        try:
            if hasattr(self.api, "get_user_info"):
                user_info = self.api.get_user_info()
                if user_info.get("logged_in"):
                    info_text = f"""
用户信息:
- 用户ID: {user_info.get('musicid', 'Un known')}
- UIN: {user_info.get('uin', 'Unknown')}
- 登录状态: 已登录
                    """.strip()
                else:
                    info_text = "当前未登录"

                QMessageBox.information(self, "用户信息", info_text)
            else:
                QMessageBox.information(self, "提示", "当前API不支持用户信息查询")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"获取用户信息失败: {str(e)}")

    def show_api_settings(self):
        """显示API设置对话框"""
        from PySide6.QtWidgets import QDialog, QVBoxLayout, QCheckBox, QDialogButtonBox

        dialog = QDialog(self)
        dialog.setWindowTitle("API设置")
        dialog.setFixedSize(300, 150)

        layout = QVBoxLayout()

        # 自动登录选项
        auto_login_cb = QCheckBox("启动时自动登录")
        auto_login_cb.setChecked(False)  # 默认不自动登录
        layout.addWidget(auto_login_cb)

        # 按钮
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        dialog.setLayout(layout)

        if dialog.exec() == QDialog.DialogCode.Accepted:
            # 保存设置到配置文件
            self._save_api_settings(auto_login_cb.isChecked())

            QMessageBox.information(self, "提示", "设置已保存，重启程序后生效")

    def _save_api_settings(self, auto_login):
        """保存API设置"""
        try:
            # 读取现有配置
            existing_config = {}
            if self.config_file.exists():
                with open(self.config_file, "r", encoding="utf-8") as f:
                    existing_config = json.loads(f.read())

            # 更新API设置
            existing_config["auto_login"] = auto_login

            # 保存配置
            with open(self.config_file, "w", encoding="utf-8") as f:
                json.dump(existing_config, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"保存API设置失败: {e}")

    def show_about(self):
        """显示关于对话框"""
        about_text = """
QQ音乐下载器 v2.0

基于QQMusicApi库重构，支持：
- 歌曲搜索和下载
- 专辑和歌单下载
- 多种音质选择
- 用户登录功能
- 批量下载

开发者: alien
修改者: Amamiyaren
        """.strip()

        QMessageBox.about(self, "关于", about_text)
