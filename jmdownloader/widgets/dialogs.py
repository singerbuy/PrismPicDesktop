"""Modal dialogs: JM login and confirmation prompts."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..models import UserProfile
from ..service import JMService
from ..theme import apply_dark_titlebar, icon
from ..workers import run_async
from .base import Avatar, Spinner, label, text_button


class LoginDialog(QDialog):
    def __init__(self, service: JMService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.profile: UserProfile | None = None
        self.setWindowTitle("登录 JM")
        self.setModal(True)
        self.setFixedWidth(500)
        self.setMinimumHeight(470)
        self.setWindowIcon(icon("user", "#E8843C", 24))
        self._build()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_dark_titlebar(self)

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(30, 28, 30, 26)
        root.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(14)
        avatar = Avatar("JM", 54)
        head.addWidget(avatar)
        title_box = QVBoxLayout()
        title_box.setSpacing(3)
        title = label("登录 JM 账号", "h2")
        subtitle = label("同步收藏夹、作者信息与个人资料", "muted")
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        head.addLayout(title_box)
        head.addStretch(1)
        root.addLayout(head)
        root.addSpacing(4)

        user_label = label("用户名 / 邮箱", "dim")
        self.username = QLineEdit()
        self.username.setPlaceholderText("请输入 JM 用户名")
        self.username.setMinimumHeight(44)
        self.username.setClearButtonEnabled(True)
        root.addWidget(user_label)
        root.addWidget(self.username)

        pass_label = label("密码", "dim")
        self.password = QLineEdit()
        self.password.setPlaceholderText("请输入密码")
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setMinimumHeight(44)
        eye_action = self.password.addAction(icon("eye", "#8C6B5A", 17), QLineEdit.TrailingPosition)
        eye_action.setCheckable(True)
        eye_action.triggered.connect(self._toggle_password)
        root.addWidget(pass_label)
        root.addWidget(self.password)

        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #D9534F; font-size: 11px;")
        self.error_label.hide()
        root.addWidget(self.error_label)

        options = QHBoxLayout()
        self.remember = QCheckBox("记住登录状态（仅保存 Cookie）")
        self.remember.setChecked(True)
        options.addWidget(self.remember)
        options.addStretch(1)
        forgot = label("登录信息由 JM 官方校验", "dim")
        options.addWidget(forgot)
        root.addLayout(options)
        root.addStretch(1)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.spinner = Spinner(18)
        self.spinner.hide()
        actions.addWidget(self.spinner)
        self.status_label = label("", "muted")
        actions.addWidget(self.status_label)
        actions.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        self.login_btn = text_button("登录", "login", cls="primary")
        self.login_btn.setMinimumWidth(120)
        self.login_btn.setMinimumHeight(42)
        self.login_btn.clicked.connect(self._submit)
        actions.addWidget(cancel)
        actions.addWidget(self.login_btn)
        root.addLayout(actions)

        note = label("提示：本软件不会保存你的密码，只保存 JM 返回的登录会话。", "dim")
        note.setWordWrap(True)
        root.addWidget(note)

    def _toggle_password(self, checked: bool) -> None:
        self.password.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)

    def _submit(self) -> None:
        username = self.username.text().strip()
        password = self.password.text()
        if not username or not password:
            self._show_error("请输入用户名和密码")
            return
        self.error_label.hide()
        self.login_btn.setEnabled(False)
        self.login_btn.setText("正在登录…")
        self.spinner.start()
        self.status_label.setText("正在验证账号…")
        run_async(
            self.service.login,
            username,
            password,
            persist=self.remember.isChecked(),
            on_result=self._on_success,
            on_error=self._on_error,
        )

    def _on_success(self, profile: UserProfile) -> None:
        self.profile = profile
        self.accept()

    def _on_error(self, message: str) -> None:
        self.spinner.stop()
        self.login_btn.setEnabled(True)
        self.login_btn.setText("登录")
        self.status_label.setText("")
        self._show_error(message)

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.show()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not self.login_btn.isEnabled():
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._submit()
            return
        super().keyPressEvent(event)


class ConfirmDialog(QDialog):
    def __init__(
        self,
        title: str,
        message: str,
        confirm_text: str = "确认",
        parent: QWidget | None = None,
        *,
        danger: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setFixedWidth(460)
        root = QVBoxLayout(self)
        root.setContentsMargins(26, 24, 26, 22)
        root.setSpacing(12)
        title_label = label(title, "h3")
        body = label(message, "muted", wrap=True)
        body.setMinimumHeight(40)
        root.addWidget(title_label)
        root.addWidget(body)
        root.addSpacing(6)
        actions = QHBoxLayout()
        actions.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = text_button(confirm_text, None, cls="danger" if danger else "primary")
        ok.setMinimumWidth(110)
        ok.clicked.connect(self.accept)
        actions.addWidget(cancel)
        actions.addWidget(ok)
        root.addLayout(actions)

    @classmethod
    def ask(
        cls,
        parent: QWidget,
        title: str,
        message: str,
        confirm_text: str = "确认",
        *,
        danger: bool = False,
    ) -> bool:
        dialog = cls(title, message, confirm_text, parent, danger=danger)
        return dialog.exec() == QDialog.Accepted
