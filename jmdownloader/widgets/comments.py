"""Album comments panel: browse, post, reply and delete JM comments."""
from __future__ import annotations

import logging
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..models import AlbumComment
from ..workers import run_async
from .base import label, text_button
from .dialogs import ConfirmDialog

log = logging.getLogger(__name__)


class CommentsPanel(QFrame):
    """Comments section embedded in the album detail page."""

    def __init__(self, ctx, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._album_id = ""
        self._token = 0
        self._page = 1
        self._page_count = 1
        self._loading = False
        self._sending = False
        self._reply_to: AlbumComment | None = None
        self._comments: list[AlbumComment] = []
        self._logged = bool(self.ctx.service.is_logged_in)
        self._build()
        self.refresh_login_state(reload=False)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        self.setProperty("card", "true")
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 18)
        root.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(9)
        title = label("评论", "h2")
        head.addWidget(title)
        self.count_label = label("", "muted")
        head.addWidget(self.count_label)
        self.refresh_btn = text_button("刷新", "refresh", cls="ghost")
        self.refresh_btn.clicked.connect(self._reload)
        head.addWidget(self.refresh_btn)
        head.addStretch(1)
        root.addLayout(head)

        self.status_label = label("", "dim", wrap=True)
        root.addWidget(self.status_label)

        self.list_container = QWidget()
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(9)
        root.addWidget(self.list_container)

        self.empty_label = label("还没有评论，来发表第一条吧。", "dim")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.hide()
        root.addWidget(self.empty_label)

        more_row = QHBoxLayout()
        more_row.addStretch(1)
        self.more_btn = text_button("加载更多评论", "chevron_down", cls="soft")
        self.more_btn.clicked.connect(self.load_more)
        self.more_btn.hide()
        more_row.addWidget(self.more_btn)
        more_row.addStretch(1)
        root.addLayout(more_row)

        self.composer = QFrame()
        self.composer.setProperty("card", "soft")
        cl = QVBoxLayout(self.composer)
        cl.setContentsMargins(12, 10, 12, 10)
        cl.setSpacing(8)
        self.reply_row = QWidget()
        rl = QHBoxLayout(self.reply_row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)
        self.reply_label = label("", "accent")
        rl.addWidget(self.reply_label)
        rl.addStretch(1)
        cancel_reply = text_button("取消回复", None, cls="ghost")
        cancel_reply.clicked.connect(self.cancel_reply)
        rl.addWidget(cancel_reply)
        self.reply_row.hide()
        cl.addWidget(self.reply_row)

        self.input = QPlainTextEdit()
        self.input.setPlaceholderText("写下你的评论…（最多 500 字）")
        self.input.setFixedHeight(76)
        cl.addWidget(self.input)
        send_row = QHBoxLayout()
        send_row.addStretch(1)
        self.send_btn = text_button("发表评论", "check", cls="primary")
        self.send_btn.clicked.connect(self.send_comment)
        send_row.addWidget(self.send_btn)
        cl.addLayout(send_row)
        root.addWidget(self.composer)

        self.login_row = QWidget()
        ll = QHBoxLayout(self.login_row)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(10)
        ll.addWidget(label("登录 JM 账号后可发表评论、回复和删除自己的评论", "dim"))
        ll.addStretch(1)
        login_btn = text_button("登录 JM", "login", cls="primary")
        login_btn.clicked.connect(lambda _checked=False: self.ctx.login(False))
        ll.addWidget(login_btn)
        root.addWidget(self.login_row)

    # ------------------------------------------------------------------
    def refresh_login_state(self, *, reload: bool = True) -> None:
        logged = bool(self.ctx.service.is_logged_in)
        changed = logged != self._logged
        self._logged = logged
        self.composer.setVisible(logged)
        self.login_row.setVisible(not logged)
        if changed and reload and self._album_id:
            self._reload()

    def clear(self) -> None:
        self._album_id = ""
        self._token += 1
        self._comments = []
        self._page = 1
        self._page_count = 1
        self._loading = False
        self._clear_list()
        self.empty_label.hide()
        self.more_btn.hide()
        self.count_label.setText("")
        self.status_label.setText("")
        self.cancel_reply()

    def set_album(self, album_id: str, comment_count: int = 0) -> None:
        album_id = str(album_id or "").strip()
        if not album_id:
            self.clear()
            return
        self._album_id = album_id
        if comment_count:
            self.count_label.setText(f"评论 · {int(comment_count):,}")
        self.refresh_login_state(reload=False)
        self._reload()

    # ------------------------------------------------------------------
    def _clear_list(self) -> None:
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _reload(self) -> None:
        if not self._album_id:
            return
        self._token += 1
        self._page = 1
        self._page_count = 1
        self._comments = []
        self._loading = False
        self._clear_list()
        self.empty_label.hide()
        self.more_btn.hide()
        self.status_label.setText("正在加载评论…")
        self._load_page(1, reset=True)

    def load_more(self) -> None:
        if self._loading or self._page >= self._page_count:
            return
        self.more_btn.setEnabled(False)
        self._load_page(self._page + 1, reset=False)

    def _load_page(self, page: int, *, reset: bool) -> None:
        if not self._album_id:
            return
        token = self._token
        self._loading = True
        if reset:
            self.more_btn.hide()
        run_async(
            self.ctx.service.album_comments,
            self._album_id,
            page,
            on_result=lambda result, t=token, p=page, r=reset: self._on_page(
                t, result, p, reset=r
            ),
            on_error=lambda message, t=token: self._on_error(t, message),
        )

    def _on_page(self, token: int, result, page: int, *, reset: bool) -> None:
        if token != self._token or not self._album_id:
            return
        self._loading = False
        self._page = page
        self._page_count = max(1, int(result.page_count or 1))
        if reset:
            self._comments = []
            self._clear_list()
        self._comments.extend(result.comments or [])
        for comment in result.comments or []:
            self._add_comment(comment, 0)
        total = int(result.total or result.comment_count or len(self._comments))
        self.count_label.setText(f"评论 · {total:,}")
        self.status_label.setText("")
        self.empty_label.setVisible(not self._comments)
        self.more_btn.setEnabled(True)
        self.more_btn.setVisible(self._page < self._page_count)

    def _on_error(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self._loading = False
        self.more_btn.setEnabled(True)
        self.status_label.setText(f"评论加载失败：{message}")
        if not self._comments:
            self.empty_label.hide()

    # ------------------------------------------------------------------
    @staticmethod
    def _format_time(value) -> str:
        if value is None:
            return ""
        if isinstance(value, (int, float)):
            try:
                return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(value)))
            except Exception:
                return str(value)
        return str(value)

    def _add_comment(self, comment: AlbumComment, depth: int) -> None:
        card = QFrame()
        card.setProperty("card", "soft")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 9, 12, 10)
        layout.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(8)
        author = label(comment.display_author, "h3")
        author.setStyleSheet("font-size: 13px;")
        head.addWidget(author)
        if comment.is_spoiler:
            spoiler = label("剧透", "tag")
            spoiler.setStyleSheet(
                "background: rgba(232, 132, 60, 30); color: #CC7435;"
                "border: 1px solid rgba(232, 132, 60, 46); border-radius: 6px;"
                "padding: 1px 6px; font-size: 10px;"
            )
            head.addWidget(spoiler)
        created = self._format_time(comment.created_at)
        if created:
            time_label = label(created, "dim")
            time_label.setStyleSheet("font-size: 11px;")
            head.addWidget(time_label)
        if comment.likes:
            likes = label(f"♥ {comment.likes}", "dim")
            likes.setStyleSheet("font-size: 11px;")
            head.addWidget(likes)
        head.addStretch(1)
        layout.addLayout(head)

        content = label(comment.content or "", "muted", wrap=True)
        content.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(content)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        actions.addStretch(1)
        reply_btn = text_button("回复", None, cls="ghost")
        reply_btn.clicked.connect(
            lambda _checked=False, c=comment: self.begin_reply(c)
        )
        actions.addWidget(reply_btn)
        uid = ""
        username = ""
        profile = self.ctx.service.profile
        if profile is not None:
            uid = profile.uid or ""
            username = profile.username or ""
        if self._logged and comment.is_mine(uid, username):
            delete_btn = text_button("删除", "trash", cls="ghost")
            delete_btn.clicked.connect(
                lambda _checked=False, c=comment: self.delete_comment(c)
            )
            actions.addWidget(delete_btn)
        layout.addLayout(actions)

        if comment.replies:
            reply_box = QWidget()
            rl = QVBoxLayout(reply_box)
            rl.setContentsMargins(18 if depth < 3 else 0, 4, 0, 0)
            rl.setSpacing(6)
            for reply in comment.replies:
                reply_widget = self._build_reply(reply, depth + 1)
                rl.addWidget(reply_widget)
            layout.addWidget(reply_box)

        self.list_layout.addWidget(card)

    def _build_reply(self, comment: AlbumComment, depth: int) -> QWidget:
        wrapper = QFrame()
        wrapper.setProperty("card", "soft")
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(10, 7, 10, 8)
        layout.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(7)
        author = label(comment.display_author, "h3")
        author.setStyleSheet("font-size: 12px;")
        head.addWidget(author)
        created = self._format_time(comment.created_at)
        if created:
            time_label = label(created, "dim")
            time_label.setStyleSheet("font-size: 10px;")
            head.addWidget(time_label)
        if comment.likes:
            head.addWidget(label(f"♥ {comment.likes}", "dim"))
        head.addStretch(1)
        layout.addLayout(head)
        content = label(comment.content or "", "muted", wrap=True)
        content.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(content)
        actions = QHBoxLayout()
        actions.setSpacing(6)
        actions.addStretch(1)
        reply_btn = text_button("回复", None, cls="ghost")
        reply_btn.clicked.connect(
            lambda _checked=False, c=comment: self.begin_reply(c)
        )
        actions.addWidget(reply_btn)
        uid = ""
        username = ""
        profile = self.ctx.service.profile
        if profile is not None:
            uid = profile.uid or ""
            username = profile.username or ""
        if self._logged and comment.is_mine(uid, username):
            delete_btn = text_button("删除", "trash", cls="ghost")
            delete_btn.clicked.connect(
                lambda _checked=False, c=comment: self.delete_comment(c)
            )
            actions.addWidget(delete_btn)
        layout.addLayout(actions)

        if comment.replies:
            nested = QWidget()
            nl = QVBoxLayout(nested)
            nl.setContentsMargins(16 if depth < 3 else 0, 4, 0, 0)
            nl.setSpacing(6)
            for reply in comment.replies:
                nl.addWidget(self._build_reply(reply, depth + 1))
            layout.addWidget(nested)
        return wrapper

    # ------------------------------------------------------------------
    def begin_reply(self, comment: AlbumComment) -> None:
        if not self.ctx.service.is_logged_in:
            self.ctx.toast("请先登录 JM 账号", "warning")
            self.ctx.login(False)
            if self.ctx.service.is_logged_in:
                self.begin_reply(comment)
            return
        self._reply_to = comment
        self.reply_label.setText(f"回复 @{comment.display_author}")
        self.reply_row.show()
        self.input.setFocus()

    def cancel_reply(self) -> None:
        self._reply_to = None
        self.reply_row.hide()
        self.reply_label.setText("")

    def send_comment(self) -> None:
        if not self.ctx.service.is_logged_in:
            self.ctx.toast("请先登录 JM 账号", "warning")
            self.ctx.login(False)
            if self.ctx.service.is_logged_in:
                self.send_comment()
            return
        if self._sending or not self._album_id:
            return
        text = self.input.toPlainText().strip()
        if not text:
            self.ctx.toast("请输入评论内容", "warning")
            return
        self._sending = True
        self.send_btn.setEnabled(False)
        self.send_btn.setText("发送中…")
        parent_id = self._reply_to.comment_id if self._reply_to else None
        run_async(
            self.ctx.service.post_comment,
            self._album_id,
            text,
            parent_id,
            on_result=self._on_posted,
            on_error=self._on_post_failed,
        )

    def _on_posted(self, result) -> None:
        self._sending = False
        self.send_btn.setEnabled(True)
        self.send_btn.setText("发表评论")
        self.input.clear()
        self.cancel_reply()
        message = ""
        if isinstance(result, dict):
            message = str(result.get("message") or "")
        self.ctx.toast(message or "评论已发表", "success")
        self._reload()

    def _on_post_failed(self, message: str) -> None:
        self._sending = False
        self.send_btn.setEnabled(True)
        self.send_btn.setText("发表评论")
        handler = getattr(self.ctx.window, "_maybe_expire_session", None)
        if callable(handler) and handler(message):
            return
        self.ctx.toast(message or "评论发表失败", "error", 3500)

    def delete_comment(self, comment: AlbumComment) -> None:
        if not self.ctx.service.is_logged_in:
            self.ctx.toast("请先登录 JM 账号", "warning")
            return
        if not comment.comment_id:
            return
        if not ConfirmDialog.ask(
            self.ctx.window,
            "删除评论",
            "确定删除这条评论吗？删除后无法恢复。",
            "删除",
            danger=True,
        ):
            return
        run_async(
            self.ctx.service.delete_comment,
            comment.comment_id,
            self._album_id,
            on_result=self._on_deleted,
            on_error=self._on_delete_failed,
        )

    def _on_deleted(self, result) -> None:
        message = ""
        if isinstance(result, dict):
            message = str(result.get("message") or "")
        self.ctx.toast(message or "评论已删除", "success")
        self._reload()

    def _on_delete_failed(self, message: str) -> None:
        handler = getattr(self.ctx.window, "_maybe_expire_session", None)
        if callable(handler) and handler(message):
            return
        self.ctx.toast(message or "删除评论失败", "error", 3500)
