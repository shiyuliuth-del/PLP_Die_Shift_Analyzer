"""Machine-local KLayout settings and runtime capability controls."""
from .qt_compat import QtCore, QtWidgets as W


class NativeTools:
    def __init__(self, window, form):
        from .native_backend import configured_path,module_only
        self.w=window
        self.available=None
        self.worker=None
        self.signature=None
        self.pending=QtCore.QTimer(window);self.pending.setSingleShot(True);self.pending.timeout.connect(self.apply)
        row=W.QHBoxLayout()
        self.path=W.QLineEdit(configured_path())
        self.path.setPlaceholderText('安装目录或 KLayout 可执行文件')
        row.addWidget(self.path,1)
        browse=W.QPushButton('浏览…');row.addWidget(browse)
        apply=W.QPushButton('应用');row.addWidget(apply)
        self.internal=W.QCheckBox()
        self.internal.setAccessibleName('仅使用内置 KLayout Python 包')
        self.internal.setToolTip('勾选后仅使用内置 KLayout Python 包，不启动系统安装的 KLayout')
        self.internal.setChecked(module_only())
        caption=W.QWidget();label=W.QHBoxLayout(caption);label.setContentsMargins(0,0,0,0)
        label.addWidget(self.internal)
        label.addWidget(W.QLabel('KLayout 安装位置'))
        form.addRow(caption,row)
        self.path_controls=(self.path,browse,apply)
        self.switch_pending=False
        for field in self.path_controls:field.setEnabled(not self.internal.isChecked())
        self.internal.toggled.connect(self.select_engine)
        self.status=W.QLabel('正在检测 KLayout…')
        self.status.setWordWrap(True);form.addRow(self.status)
        browse.clicked.connect(self.browse);apply.clicked.connect(self.apply);self.path.returnPressed.connect(self.apply)
        self.path.editingFinished.connect(self.path_edited)

    def select_engine(self,checked):
        for field in self.path_controls:field.setEnabled(not checked)
        self.switch_pending=True
        self.pending.start(0)

    def browse(self):
        path,_=W.QFileDialog.getOpenFileName(self.w,'选择 KLayout 可执行文件',self.path.text())
        if path:self.path.setText(path);self.apply()

    def path_edited(self):
        from .native_backend import configured_path
        if self.path.text().strip()!=configured_path():self.pending.start(0)

    def apply(self):
        self.pending.stop()
        if self.w._closing or self.w.remote_locked:return
        if self.worker is not None:
            self.pending.start(150);return
        if self.w._tasks:
            self.w.statusBar().showMessage('当前任务结束后将检测 KLayout 位置。')
            self.pending.start(200);return
        if self.switch_pending:
            self.switch_pending=False
            self.probe(module=self.internal.isChecked())
        elif not self.internal.isChecked():
            self.probe(self.path.text())

    def probe(self,path=None,*,module=None):
        if self.worker is not None:return
        from .native_backend import backend,apply_path,select_module
        from .gui import Worker
        self.status.setText('正在检测 KLayout…')
        def work(_):
            try:
                if module is not None:return (True,select_module(module))
                return (True,backend().info if path is None else apply_path(path))
            except (ValueError,OSError,RuntimeError) as exc:
                if path is not None:
                    try:return (True,dict(backend().info,path_error=str(exc)))
                    except RuntimeError:pass
                return (False,str(exc))
        worker=Worker(work,self.w);self.worker=worker
        self.w.watch_worker(worker,'检测 KLayout',quiet=True)
        worker.done.connect(self.done)
        def finished():
            self.worker=None
            worker.deleteLater()
        worker.finished.connect(finished)
        worker.start()

    def done(self,result):
        from .native_backend import module_only
        if not self.switch_pending:
            checked=module_only()
            self.internal.blockSignals(True)
            self.internal.setChecked(checked)
            self.internal.blockSignals(False)
            for field in self.path_controls:field.setEnabled(not checked)
        previous=self.available;previous_signature=self.signature
        self.available,detail=result
        self.signature=(detail.get('backend'),detail.get('version'),detail.get('executable')) if self.available else ('unavailable',)
        self.sync()
        if self.available:
            message=f"KLayout 可用 · {detail['backend']}"
            if self.internal.isChecked():message='KLayout 可用 · 内置 Python 包'
            if detail.get('executable'):message+=' · '+detail['executable']
            if detail.get('path_error'):message+='\n位置未应用：'+detail['path_error']
        else:
            message='KLayout 暂不可用 · 可打开和浏览 GDS/OAS。输入安装位置后启用 DXF、原生 DRC、重构和实测。'
            if self.internal.isChecked():message='内置 KLayout Python 包不可用。可取消勾选后使用系统安装位置。'
            self.status.setToolTip(str(detail))
        self.status.setText(message)
        if self.w._closing or self.w.data is None:return
        if (previous is not None and previous_signature!=self.signature) or (previous is None and not self.available):
            self.w.revision+=1
            self.w.cancel_previews()
            self.w.engine=self.w.current_frame=None
            self.w.plot_layout(preserve=True)
            if self.w.result is not None and self.w.worker is None and self.available:
                self.w.run_evaluation(automatic=True)
            else:self.w.request_preview(quiet=True)

    def sync(self):
        if not hasattr(self.w,'reconstruction_toggle'):return
        allowed=self.available is not False and not self.w.remote_locked
        for widget in (self.w.reconstruction_toggle,self.w.show_issues,
                       getattr(self.w,'reconstruction_compute',None),
                       getattr(self.w,'regions_import_button',None),getattr(self.w,'regions_dxf_button',None)):
            if widget is not None:widget.setEnabled(allowed)
        measured=getattr(self.w,'measured_output',None)
        if measured is not None and self.available is False and not measured.active():
            measured.toggle.setEnabled(False)
        elif measured is not None and self.available:
            measured.apply_lock()
