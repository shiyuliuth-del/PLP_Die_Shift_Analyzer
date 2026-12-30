"""Qt GUI; all IO/Excel/IPC work stays outside the GUI thread."""
import copy
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

from die_shift_studio.jobs import REALDATA_DIRECTORY
from die_shift_studio.qt_compat import QtCore, QtGui, QtWidgets as W, Signal
from . import __version__
from .excel import (
    DEFAULT_PROFILE,
    ERROR_FILTER_WHERE,
    FAIL_FILTER_WHERE,
    HEADERS,
    TASK_TABLE_HEADERS,
    format_die_pose,
    format_package_coord,
    format_task_table_row,
    import_files,
    layer_result_text,
    package_center_offset,
)
from .ws_policy import (
    STRATEGY_ITEMS,
    STRATEGY_NONE,
    STRATEGY_SPEC1_FILL_ORIGINAL,
    is_spec1_strategy,
    normalize_ws_gate,
)
from . import quadrants
from .mark_info import (
    DEFAULT_MARK_ARC_POINTS,
    MARK_SHAPES,
    MARK_TABLE_HEADERS,
    MAX_MARK_ARC_POINTS,
    MIN_MARK_ARC_POINTS,
    format_mark_number,
    normalize_mark_arc_points,
    normalize_mark_list,
    normalize_mark_shape,
    safe_analyze_panel_marks,
)
from .measurements import HEADINGS, SUFFIXES, folders, nominal_geometry, skips_failed_measurements
from .pose_bin import is_pose_bin_active, normalize_pose_bin_limits
from .projects import (
    copy_excel,
    copy_inputs,
    discover_templates,
    format_templates_text,
    inside,
    layer_definition_file,
    load_folder,
    reload_folder_files,
    save_folder,
    template_file,
    template_files,
    theory_coords_file,
)
from .progress_model import format_progress_percent, overall_progress_units, parse_stage_tag
from .runner import Runner, nominal_limits
from .storage import Ledger, configure_logging, read_task_metadata
from .transport import (
    BACKENDS,
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    BACKEND_DISPLAY_ORDER,
    BACKEND_LAYER,
    Transport,
    backend_display_name,
    default_endpoint,
    env_backend_dir,
    installation,
    match_backend_name,
    normalize_backend,
    resolve_app,
)
from .conversation import Conversation
from .instances import connect as connect_instance, project_matches
from .widgets import table_frame, ConversationColors, LoadingOverlay


def _is_workbench_session():
    """Return True when DIE_SHIFT_WORKBENCH=1 (or truthy) is set for isolated parallel sessions."""
    return str(os.environ.get('DIE_SHIFT_WORKBENCH', '')).strip().lower() in ('1', 'true', 'yes', 'on')


def _launched_from_workbench():
    """Detect whether RealDataAnalyse was launched by DieShiftWorkbench."""
    if any(
        (os.environ.get(key) or '').strip()
        for key in ('PLP_WF_WORKSPACE', 'PLP_WF_NODE_ID', 'PLP_WF_TOOL_KEY', 'PLP_WF_STARTUP_CONFIG', 'DIE_SHIFT_WORKBENCH')
    ):
        return True
    try:
        import psutil
        cur = psutil.Process(os.getpid())
        for _ in range(3):
            parent = cur.parent()
            if parent is None:
                break
            pname = (parent.name() or '').casefold()
            if 'dieshiftworkbench' in pname or 'plp_workflow' in pname:
                return True
            cur = parent
    except Exception:
        pass
    return False


def _should_open_task_tab(initial_tab=None):
    """Return True when RealDataAnalyse should land directly on the Task Run tab."""
    if isinstance(initial_tab, str) and initial_tab.strip().lower() in ('task', 'tasks', 'task_run', 'run', '任务运行'):
        return True
    env_tab = (os.environ.get('PLP_WF_INITIAL_TAB') or '').strip().lower()
    if env_tab in ('task', 'tasks', 'task_run', 'run', '任务运行'):
        return True
    return _launched_from_workbench()


COMMANDS = {
    'ping': {}, 'info': {}, 'app.start': {}, 'project.open': {'path': ''},
    'project.close': {}, 'session.prepare': {},
    'output.configure': {'output_directory': '', 'max_threads': 0, 'max_memory_mb': 0},
    'preview.submit': {'dies': [{'die': 1, 'dx_um': 0, 'dy_um': 0, 'angle_deg': 0}]},
    'export.gds': {'filename': 'measured.gds'},
    'batch.begin': {'filename': 'measured.oas', 'output_policy': 'omit_failed_regions',
                    'nominal_bypass': False, 'allow_drc_skip': False, 'create_cells': True, 'compress_output': True},
    'batch.submit': {'batch_id': '', 'cell': 'Package_000001', 'position_um': [0, 0], 'dies': [],
                     'use_nominal': False, 'skip_drc': False},
    'batch.end': {'batch_id': ''}, 'task.get': {'task_id': ''},
    'task.issues': {'task_id': '', 'offset': 0, 'limit': 128},
    'compute.cancel': {}, 'app.shutdown': {},
}


class _BackendComboBox(W.QComboBox):
    """QComboBox displaying Scheme 1/2/3 labels while remaining compatible with canonical backend IDs."""

    def setCurrentText(self, text):
        canonical = match_backend_name(text)
        super().setCurrentText(backend_display_name(canonical) if canonical else str(text))

    def findText(self, text, *args, **kwargs):
        idx = super().findText(text, *args, **kwargs)
        if idx >= 0:
            return idx
        canonical = match_backend_name(text)
        if canonical:
            return super().findText(backend_display_name(canonical), *args, **kwargs)
        return -1


class _NoWheelComboBox(W.QComboBox):
    """QComboBox for table cells that ignores accidental mouse-wheel scrolling when unfocused."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setFocusPolicy(getattr(QtCore.Qt, 'FocusPolicy', QtCore.Qt).StrongFocus)

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class Worker(QtCore.QThread):
    message = Signal(object)
    done = Signal(object, object)

    def __init__(self, function, parent):
        super().__init__(parent)
        self.function = function
        self.stop = threading.Event()

    def run(self):
        try:
            result = self.function(self.stop, self.message.emit)
            self.done.emit(result, None)
        except Exception as exc:
            self.done.emit(None, str(exc) or exc.__class__.__name__)


class ProgressBar(W.QProgressBar):
    """Single continuous fill and one centered label, independent of Windows chunks."""
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(30)
        self.setTextVisible(False)
        self.detail = '就绪 · 请选择项目文件夹'
        self.started = None
        self.start_time = None
        self.end_time = None
        self.elapsed = 0.0
        self.base_elapsed = 0.0
        self.failed = False
        self.count_only = False
        self.error_packages = 0
        self.failed_packages = 0
        self.spec1_packages = 0
        self.show_spec1 = False
        self.min_width_um = None
        self.min_spacing_um = None
        self.package_label = ''
        self._completed_packages = 0
        self._sealed_packages = 0
        self._total_packages = 0
        self.clock_timer = QtCore.QTimer(self)
        self.clock_timer.setTimerType(getattr(QtCore.Qt, 'TimerType', QtCore.Qt).PreciseTimer)
        self.clock_timer.setInterval(1000)
        self.clock_timer.timeout.connect(self.refresh_label)

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.fillRect(rect, QtGui.QColor('#edf2f7'))
        span = max(1, self.maximum() - self.minimum())
        fraction = max(0., min(1., (self.value() - self.minimum()) / span))
        fill = QtCore.QRect(rect)
        fill.setWidth(round(rect.width() * fraction))
        painter.fillRect(fill, QtGui.QColor('#efb3ad' if self.failed else '#79bce8'))
        painter.setPen(QtGui.QColor('#8796a5'))
        painter.drawRect(rect)
        painter.setPen(QtGui.QColor('#142536'))
        label = self.label(fraction)
        alignment = getattr(QtCore.Qt, 'AlignmentFlag', QtCore.Qt).AlignCenter
        elide = getattr(QtCore.Qt, 'TextElideMode', QtCore.Qt).ElideRight
        painter.drawText(rect.adjusted(8, 0, -8, 0), alignment, self.fontMetrics().elidedText(label, elide, rect.width() - 16))

    def label(self, fraction, *, include_end=False):
        percent = f'{format_progress_percent(fraction)} · ' if self.maximum() > 1 and (not self.count_only or self.value() > 0) else ''
        elapsed = int(self.base_elapsed + (time.monotonic() - self.started)) if self.started is not None else int(self.elapsed)
        started = time.strftime('%H:%M:%S', time.localtime(self.start_time)) if self.start_time is not None else '--:--:--'
        duration = f'{elapsed // 3600:02d}:{elapsed // 60 % 60:02d}:{elapsed % 60:02d}'
        times = f'开始 {started} · 总耗时 {duration} · '
        if include_end and self.end_time is not None:
            times += f'结束 {time.strftime("%H:%M:%S", time.localtime(self.end_time))} · '
        ws_w = f'{self.min_width_um:.2f}' if self.min_width_um is not None else '--'
        ws_s = f'{self.min_spacing_um:.2f}' if self.min_spacing_um is not None else '--'
        ws_text = f'W/S:{ws_w}/{ws_s}'
        spec1_text = f' · 超规格1 {self.spec1_packages}' if self.show_spec1 else ''
        return f'{percent}{times}ERROR {self.error_packages} · FAIL {self.failed_packages}{spec1_text} · {ws_text} · {self.detail}'

    def set_show_spec1(self, show):
        flag = bool(show)
        if self.show_spec1 != flag:
            self.show_spec1 = flag
            self.refresh_label()

    def begin(self, base_elapsed=0.0):
        self.base_elapsed = max(0.0, float(base_elapsed or 0.0))
        self.elapsed = self.base_elapsed
        self.started = time.monotonic()
        self.start_time = time.time()
        self.end_time = None
        self.count_only = False
        self.error_packages = 0
        self.failed_packages = 0
        self.spec1_packages = 0
        self.min_width_um = None
        self.min_spacing_um = None
        self.package_label = ''
        self._completed_packages = 0
        self._sealed_packages = 0
        self._total_packages = 0
        self.setValue(0)
        self.clock_timer.start()

    def sync_elapsed(self, elapsed_seconds):
        value = max(0.0, float(elapsed_seconds or 0.0))
        self.base_elapsed = value
        self.elapsed = value
        if self.started is not None:
            self.started = time.monotonic()

    def finish(self):
        self.end_time = time.time()
        if self.started is not None:
            self.elapsed = self.base_elapsed + max(0.0, time.monotonic() - self.started)
        self.started = None
        self.clock_timer.stop()
        self.refresh_label()

    def status(self, text, current=None, total=None):
        self.detail = str(text).replace('\n', ' ')
        if current is not None:
            self.setRange(0, max(1, int(total or 1)))
            self.setValue(int(current))
        self.refresh_label()

    def refresh_label(self):
        self.setToolTip(self.label(self.value() / max(1, self.maximum()), include_end=True))
        self.update()

    def update_ws(self, min_width_um=None, min_spacing_um=None):
        if min_width_um is not None:
            self.min_width_um = float(min_width_um)
        if min_spacing_um is not None:
            self.min_spacing_um = float(min_spacing_um)

    @staticmethod
    def stage_value(stage_index, stage_total, stage_fraction=0.0, *, completed=0, total=0, sealed=None):
        return overall_progress_units(
            stage_index=stage_index,
            stage_total=stage_total,
            stage_fraction=stage_fraction,
            completed=completed,
            total=total,
            sealed=sealed,
        )

    def package_status(self, completed, total, published, failed_packages=0, error_packages=None, *,
                       stage=None, sealed=None, min_width_um=None, min_spacing_um=None,
                       spec1_packages=None, show_spec1=None):
        self.count_only = True
        self._completed_packages = max(self._completed_packages, int(completed or 0)) if total else 0
        self._total_packages = max(0, int(total or 0))
        if sealed is not None:
            self._sealed_packages = max(self._sealed_packages, int(sealed or 0)) if total else 0
        self.package_label = f'已完成 {completed} / {total}'
        self.failed_packages = failed_packages
        if spec1_packages is not None:
            self.spec1_packages = int(spec1_packages)
        if show_spec1 is not None:
            self.show_spec1 = bool(show_spec1)
        self.error_packages = max(
            failed_packages,
            self.spec1_packages if self.show_spec1 else 0,
            error_packages if error_packages is not None else failed_packages,
        )
        self.update_ws(min_width_um, min_spacing_um)
        if published:
            fill = 10000
        elif stage:
            s_idx, s_tot = parse_stage_tag(stage)
            if s_idx <= 0:
                s_idx = 3
            if s_tot <= 0:
                s_tot = 6 if '/6]' in str(stage) else 8
            eff_sealed = self._sealed_packages if s_tot == 8 else None
            fill = overall_progress_units(
                stage_index=s_idx,
                stage_total=s_tot,
                completed=completed,
                total=total,
                sealed=eff_sealed,
            )
            fill = max(self.value(), fill)
        else:
            fill = overall_progress_units(stage_index=0, completed=completed, total=total)
        display = f'{stage} · {self.package_label}' if stage else self.package_label
        self.status(display, fill, 10000)


class Window(W.QMainWindow):
    def __init__(self, *, no_global_queue=None):
        super().__init__()
        from die_shift_studio.app_icon import window_icon
        self.setWindowIcon(window_icon(green=True))
        self.setWindowTitle('RealDataAnalyse ' + __version__)
        self.resize(1120, 860)
        self.worker = None
        self.completion_dialog = None
        self.pending_close = False
        self._closed = False
        self._no_global_queue = no_global_queue
        self._workbench_isolated = _is_workbench_session()
        self._backend_spinner_active = False
        self._backend_spinner_depth = 0
        self._create_cells_by_backend = {
            BACKEND_DIE_SHIFT: False,
            BACKEND_DIE_WARP: False,
            BACKEND_LAYER: False,
        }
        self._syncing_create_cells = False
        self._startup_backend_dirs = {}
        self._startup_resource_baseline = {}
        self._startup_layer_definition = None
        self._startup_layer_def_folder = None
        self._startup_layer_def_path = None
        self._startup_compute_overrides = None
        self._startup_compute_folder = None
        self._applying_startup_resources = False
        self._wf_status_file = None
        self._wf_result_file = None
        self._wf_cancel_file = None
        self._wf_auto_close_on_error = False
        self._wf_reporter = None
        self._wf_cancel_timer = None
        self._wf_exit_code = 0
        self._wf_cancelled = False
        self._automation_failed = False
        self._live_map_active = threading.Event()
        self._task_ro_conn = None
        self._task_ro_ident = None
        self._task_ro_data_version = None
        self._task_last_idle_sig = None
        self._task_last_query_key = None
        self._task_last_refresh_mono = 0.0
        self._task_last_total = 0
        self.page = 0
        self.project_root = None
        self.measurement = None
        self.excluded_excel = set()
        self.operation = ''
        self.last_log_update = 0
        self.shared_profile = copy.deepcopy(DEFAULT_PROFILE)
        self.file_profiles = {}
        self.mapping_file = None
        self.mapping_mode = True
        self.mapping_guard = False
        self._marks_guard = False
        self._marks_customized = False
        self.settings = QtCore.QSettings('DieShiftAnalyze', 'RealDataAnalyse')
        self.installation_key = sha256(os.path.normcase(str(installation().resolve())).encode()).hexdigest()[:24]
        self.logger = configure_logging(installation())
        self.logger.info('RealDataAnalyse %s started', __version__)
        self.conversation = Conversation(message_limit=4000, display=False)
        self.conversation.set_root(installation())
        self.bindings = {}
        base = W.QWidget()
        self.setCentralWidget(base)
        layout = W.QVBoxLayout(base)
        connection = W.QGroupBox('连接与工程')
        form = W.QFormLayout(connection)
        backend_row = W.QHBoxLayout()
        self.backend_combo = _BackendComboBox()
        for backend_id in BACKEND_DISPLAY_ORDER:
            self.backend_combo.addItem(backend_display_name(backend_id), backend_id)
        if self._workbench_isolated:
            saved_backend = normalize_backend(os.environ.get('RDA_BACKEND') or BACKEND_DIE_SHIFT)
        else:
            saved_backend = normalize_backend(os.environ.get('RDA_BACKEND') or self.settings.value('backend/selected', BACKEND_DIE_SHIFT))
        self.backend_combo.setCurrentText(saved_backend)
        self.backend_dir_label = W.QLabel()
        self.backend_dir_label.setMinimumWidth(180)
        self.backend_dir_button = W.QPushButton('选择程序目录')
        self.backend_dir_button.setToolTip('手动选择当前所选后端程序所在目录（包含主程序 .exe / main.py / layer_compensation_service.py）')
        backend_row.addWidget(self.backend_combo)
        backend_row.addWidget(self.backend_dir_label, 1)
        backend_row.addWidget(self.backend_dir_button)
        self.layer_settings_button = W.QPushButton('分层补偿设置')
        self.layer_settings_button.clicked.connect(self.edit_layer_settings)
        backend_row.addWidget(self.layer_settings_button)
        form.addRow('计算后端', backend_row)
        folder_row = W.QHBoxLayout()
        self.folder = W.QLineEdit()
        self.folder.setPlaceholderText('输入项目文件夹，按 Enter 确认')
        self.folder.textEdited.connect(lambda _: self.folder.setStyleSheet(''))
        self.folder.editingFinished.connect(lambda: QtCore.QTimer.singleShot(0, self.apply_folder_text))
        self.folder_button = W.QPushButton('选择项目文件夹…')
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(self.folder_button)
        form.addRow('项目文件夹', folder_row)
        # Paths are project-owned state, never independent user input rows.
        self.project = W.QLineEdit(self)
        self.database = W.QLineEdit(self)
        self.output = W.QLineEdit(self)
        for state in (self.project, self.database, self.output):
            state.hide()
        self.endpoint = self.path_row(form, 'IPC入口', str(default_endpoint(saved_backend)), '*.json', 'endpoint')
        buttons = W.QHBoxLayout()
        self.connect_button = W.QPushButton('连接状态')
        self.start_button = W.QPushButton('启动预演软件')
        buttons.addWidget(self.connect_button)
        buttons.addWidget(self.start_button)
        form.addRow(buttons)
        controls = W.QHBoxLayout()
        self.dies = self.spin(controls, 'DIE数量', 1, 10000, 3)
        self.workers = self.spin(controls, '并发线程', 0, 64, 0)
        self.memory = self.spin(controls, '内存MB', 0, 1048576, 0)
        self.workers.setSpecialValueText('0（自动）')
        self.memory.setSpecialValueText('0（自动）')
        self.memory.setSingleStep(128)
        self.workers.valueChanged.connect(lambda _v: self._on_resource_spin_changed('workers'))
        self.memory.valueChanged.connect(lambda _v: self._on_resource_spin_changed('memory'))
        self.retries = self.spin(controls, '自动重试', 0, 10, 3)
        self.timeout = self.spin(controls, '任务超时秒', 0, 86400, 0)
        self.timeout.setSpecialValueText('0（无超时）')
        form.addRow(controls)
        self.bypass_enabled, self.bypass_limits = self.threshold_row(
            form, '忽略重构', '封装内每颗 DIE 的绝对偏移与旋转均严格小于对应阈值时，直接摆放共享原始图形 Cell（G_ORIGINAL），跳过重构。')
        self.skip_drc_enabled, self.skip_drc_limits = self.threshold_row(
            form, '忽略DRC', '封装内每颗 DIE 的绝对偏移与旋转均严格小于对应阈值时，按实测姿态重构并跳过普通 DRC，保留连接安全检查。')
        self.pose_bin_enabled, self.pose_bin_limits = self.threshold_row(
            form,
            '姿态量化分桶',
            '按 X(μm) / Y(μm) / 角度(°) 步长将同桶封装量化到同一代表姿态，同桶仅计算 1 次并复用共享 Cell（G_BIN_*），'
            '显著压缩最终大板 OAS 体积。最大单 DIE 姿态量化偏差为 ±步长/2，建议结合过孔 overlap 余量谨慎开启（默认关闭）。',
        )
        self.ws_gate_enabled = W.QCheckBox('线宽/线距卡控策略')
        self.ws_gate_enabled.setToolTip(
            '所有计算后端通用：按设定的线宽/线距下限卡控每个封装；违反时计入 ERROR（不与后端 DRC 重复计数）。'
            '选择「超出规格1自动填充原始图形」时，超规格1的封装将抛弃重构结果并在该位摆放共享原始图形 Cell（G_ORIGINAL）。'
        )
        self.save_final_map = W.QCheckBox('结束保存Map')
        self.save_final_map.setChecked(True)
        self.save_final_map.setToolTip(
            '默认勾选：整版计算与结果输出完成后，自动在 Output 目录保存高清「实时Map显示」最终状态截图（*_Map.png）。'
        )
        ws_header_row = W.QHBoxLayout()
        ws_header_row.setContentsMargins(0, 0, 0, 0)
        ws_header_row.addWidget(self.ws_gate_enabled)
        ws_header_row.addSpacing(18)
        ws_header_row.addWidget(self.save_final_map)
        ws_header_row.addStretch()
        form.addRow(ws_header_row)
        self.ws_gate_params_row = W.QWidget()
        ws_layout = W.QHBoxLayout(self.ws_gate_params_row)
        ws_layout.setContentsMargins(0, 0, 0, 0)
        ws_layout.addWidget(W.QLabel('应对策略'))
        self.ws_gate_strategy = W.QComboBox()
        for strategy_id, strategy_label in STRATEGY_ITEMS:
            self.ws_gate_strategy.addItem(strategy_label, strategy_id)
        ws_layout.addWidget(self.ws_gate_strategy)
        def _ws_spin(tooltip):
            spin = W.QDoubleSpinBox()
            spin.setRange(0.0, 100000.0)
            spin.setDecimals(2)
            spin.setSingleStep(0.5)
            spin.setValue(0.0)
            spin.setToolTip(tooltip)
            return spin
        ws_layout.addWidget(W.QLabel('线宽 (μm)'))
        self.ws_gate_width = _ws_spin('最小线宽卡控下限（μm，保留两位小数，0 表示不限制）')
        ws_layout.addWidget(self.ws_gate_width)
        ws_layout.addWidget(W.QLabel('线距 (μm)'))
        self.ws_gate_spacing = _ws_spin('最小线距卡控下限（μm，保留两位小数，0 表示不限制）')
        ws_layout.addWidget(self.ws_gate_spacing)
        self.ws_gate_spec1_box = W.QWidget()
        spec1_layout = W.QHBoxLayout(self.ws_gate_spec1_box)
        spec1_layout.setContentsMargins(6, 0, 0, 0)
        spec1_layout.addWidget(W.QLabel('规格1 线宽 (μm)'))
        self.ws_gate_spec1_width = _ws_spin('规格1最小线宽下限（μm，保留两位小数）；低于此值将抛弃重构并填充共享原始图形 Cell')
        spec1_layout.addWidget(self.ws_gate_spec1_width)
        spec1_layout.addWidget(W.QLabel('规格1 线距 (μm)'))
        self.ws_gate_spec1_spacing = _ws_spin('规格1最小线距下限（μm，保留两位小数）；低于此值将抛弃重构并填充共享原始图形 Cell')
        spec1_layout.addWidget(self.ws_gate_spec1_spacing)
        ws_layout.addWidget(self.ws_gate_spec1_box)
        ws_layout.addStretch()
        form.addRow(self.ws_gate_params_row)
        self.ws_gate_input_widgets = (
            self.ws_gate_strategy,
            self.ws_gate_width,
            self.ws_gate_spacing,
            self.ws_gate_spec1_width,
            self.ws_gate_spec1_spacing,
        )
        self.ws_gate_enabled.toggled.connect(self.sync_ws_gate_fields)
        self.ws_gate_strategy.currentIndexChanged.connect(self.sync_ws_gate_fields)
        layout.addWidget(connection)
        tabs = W.QTabWidget()
        self.tabs = tabs
        layout.addWidget(tabs, 1)
        batch = W.QWidget()
        batch_scroll = W.QScrollArea()
        batch_scroll.setWidgetResizable(True)
        batch_scroll.setWidget(batch)
        self.info_tab = batch_scroll
        tabs.addTab(batch_scroll, '信息读取')
        batch_layout = W.QVBoxLayout(batch)
        self.reload_excel_button = W.QPushButton('重新读取')
        self.reload_excel_button.setToolTip('重新扫描并刷新当前选中项目文件夹下的 Excel / 测量表文件列表')
        self.excel_section, excel_files = self.input_section(batch_layout, 'Excel文件', True, (self.reload_excel_button,))
        row = W.QHBoxLayout()
        self.add_files = W.QPushButton('添加Excel行')
        self.remove_files = W.QPushButton('删除选中行')
        row.addWidget(self.add_files)
        row.addWidget(self.remove_files)
        row.addStretch()
        excel_files.addLayout(row)
        theory_form = W.QFormLayout()
        self.theory_coords = self.path_row(
            theory_form, '理论坐标Excel', '', '*.xlsx', 'theory_coords',
            on_pick=self.select_theory_coords,
        )
        self.theory_coords.setClearButtonEnabled(True)
        self.theory_coords.setToolTip(
            '可选：导入 MapSplitStudio 输出的大板芯片理论位置坐标 Excel（PKG_Coords 工作表）。\n'
            '有量测数据的封装严格保持原始实测大板位置不变；无量测数据但理论坐标表有记录的封装，\n'
            '会自动对齐位移至实测大板坐标系并在对应位置摆放共享原始封装 Cell（G_ORIGINAL）。'
        )
        self.layer_def_edit = self.path_row(
            theory_form, '图层定义', '', '*.layerdef.json *.json', 'layer_definition',
            on_pick=self.select_layer_definition,
        )
        self.layer_def_edit.setClearButtonEnabled(True)
        self.layer_def_edit.setPlaceholderText('自动读取工作台/项目 .layerdef.json 或工程内嵌图层定义')
        self.layer_def_edit.setToolTip(
            '可选：指定 DieShiftWorkbench「图层定义」导出的 .layerdef.json（plp_layer_definition.v1）。\n'
            '工作台连线接入或放入项目 RealDataAnalyse/LayerDef/ 时会自动识别；\n'
            '凡定义为「过孔」或「线路」的层（含不参与重构层）都会自动写入结果 OAS 的 G_COMMON 与 G_ORIGINAL。'
        )
        self.layer_def_edit.textChanged.connect(self._on_layer_def_text_changed)
        self.layer_def_status = W.QLabel()
        self.layer_def_status.setWordWrap(True)
        self.layer_def_status.setStyleSheet('QLabel { color: #1e4620; background: #edf7ed; padding: 3px 8px; border-radius: 3px; }')
        self.layer_def_status.hide()
        excel_files.addLayout(theory_form)
        excel_files.addWidget(self.layer_def_status)
        self.supplement = None
        self.supplement_label = W.QLabel()
        self.supplement_label.setWordWrap(True)
        self.supplement_label.setStyleSheet('QLabel { color: #0b5394; background: #e8f1fb; padding: 4px 8px; border-radius: 3px; }')
        self.supplement_label.hide()
        excel_files.addWidget(self.supplement_label)
        self.file_view = W.QTableWidget(0, 2)
        self.file_view.setHorizontalHeaderLabels(['使用', 'Excel文件（相对于项目文件夹）'])
        self.file_view.setColumnWidth(0, 55)
        self.file_view.horizontalHeader().setStretchLastSection(True)
        self.file_view.setSelectionBehavior(getattr(W.QAbstractItemView, 'SelectionBehavior', W.QAbstractItemView).SelectRows)
        self.file_view.setMinimumHeight(100)
        self.file_view.setMaximumHeight(160)
        _table_settings = None if self._workbench_isolated else self.settings
        self.file_frame = table_frame(self.file_view, 135, _table_settings, 'excel')
        excel_files.addWidget(self.file_frame)
        self.mapping_section, profile_layout = self.input_section(batch_layout, 'Excel列映射', False)
        self.mapping_shared = W.QCheckBox('所有 Excel 共用列映射')
        self.mapping_shared.setChecked(True)
        self.mapping_shared.setToolTip('勾选：所有Excel共用列映射；取消：点击上方Excel行编辑该文件的独立映射')
        sheet_row = W.QHBoxLayout()
        sheet_row.addWidget(self.mapping_shared)
        sheet_row.addWidget(W.QLabel('工作表'))
        self.sheet = W.QLineEdit(DEFAULT_PROFILE['sheet'])
        sheet_row.addWidget(self.sheet, 1)
        self.header_row = self.spin(sheet_row, '表头行', 1, 1048576, 1)
        profile_layout.addLayout(sheet_row)
        self.profile = W.QTableWidget(0, 3)
        self.profile.setHorizontalHeaderLabels(['数据字段', 'Excel列名', '要求 / 单位'])
        self.profile.verticalHeader().show()
        self.profile.horizontalHeader().setStretchLastSection(True)
        self.profile.setColumnWidth(0, 220)
        self.profile.setColumnWidth(1, 250)
        self.set_profile(DEFAULT_PROFILE)
        self.profile.setMinimumHeight(150)
        self.profile.setMaximumHeight(220)
        self.profile_frame = table_frame(self.profile, 230, _table_settings, 'mapping')
        profile_layout.addWidget(self.profile_frame)
        self.mark_section, marks = self.input_section(batch_layout, 'Mark信息', True)
        mark_form = W.QFormLayout()
        self.template = self.path_row(mark_form, '模板图纸', '', '*.gds *.oas *.oasis', 'template', on_pick=self.select_template, multi=True)
        self.template.setClearButtonEnabled(True)
        self.template.setToolTip('支持单个或多个 GDS/OAS 模板（Template 文件夹内所有 GDS/OAS 会自动以分号分隔载入并合并至最终 OAS）')
        marks.addLayout(mark_form)
        mark_actions = W.QHBoxLayout()
        self.add_mark_button = W.QPushButton('添加Mark')
        self.add_mark_button.setToolTip('手动新增一行 Mark 记录并可直接编辑名称、形状、X/Y 坐标及 DX/DY 尺寸')
        self.remove_mark_button = W.QPushButton('删除选中Mark')
        self.remove_mark_button.setToolTip('删除当前选中的 Mark 表格行')
        self.reload_marks_button = W.QPushButton('重新解析Mark')
        self.reload_marks_button.setToolTip('重新读取输入目录中的 *_MarkPos.csv、*_MoveMarkPos.csv 与 TransInfo/OrigTransInfo/TransRecord 换算大板 Mark 坐标')
        self.mark_arc_label = W.QLabel('Mark圆弧精度')
        self.mark_arc_points = W.QSpinBox()
        self.mark_arc_points.setRange(MIN_MARK_ARC_POINTS, MAX_MARK_ARC_POINTS)
        self.mark_arc_points.setSingleStep(16)
        self.mark_arc_points.setValue(DEFAULT_MARK_ARC_POINTS)
        self.mark_arc_points.setToolTip('同 KLayout 中的圆弧边数（完整圆周的多段线顶点数，默认 128）；数值越大圆弧边缘多段线越细。')
        self.mark_arc_label.setToolTip(self.mark_arc_points.toolTip())
        mark_actions.addWidget(self.add_mark_button)
        mark_actions.addWidget(self.remove_mark_button)
        mark_actions.addWidget(self.reload_marks_button)
        mark_actions.addSpacing(12)
        mark_actions.addWidget(self.mark_arc_label)
        mark_actions.addWidget(self.mark_arc_points)
        mark_actions.addStretch(1)
        marks.addLayout(mark_actions)
        self.mark_table = W.QTableWidget(0, len(MARK_TABLE_HEADERS))
        self.mark_table.setHorizontalHeaderLabels(list(MARK_TABLE_HEADERS))
        _mark_tooltips = (
            'Mark 名称（缺失时留空，可双击编辑）',
            'Mark 形状下拉选择（仅支持：圆形、矩形、多边形；多边形的 DX/DY 为外接包围盒 bbox 尺寸）',
            'Mark 在大板坐标系中的中心 X 坐标（μm）',
            'Mark 在大板坐标系中的中心 Y 坐标（μm）',
            'Mark 宽度尺寸 DX（μm；多边形为 bbox 宽度）',
            'Mark 高度尺寸 DY（μm；多边形为 bbox 高度）',
        )
        for _col_idx, _tip in enumerate(_mark_tooltips):
            _hdr_item = self.mark_table.horizontalHeaderItem(_col_idx)
            if _hdr_item is not None:
                _hdr_item.setToolTip(_tip)
        _edit_enum = getattr(W.QAbstractItemView, 'EditTrigger', W.QAbstractItemView)
        self.mark_table.setEditTriggers(
            _edit_enum.DoubleClicked | _edit_enum.EditKeyPressed | _edit_enum.AnyKeyPressed
        )
        self.mark_table.setSelectionBehavior(
            getattr(W.QAbstractItemView, 'SelectionBehavior', W.QAbstractItemView).SelectRows
        )
        self.mark_table.horizontalHeader().setStretchLastSection(True)
        for _col_idx, _col_w in enumerate((120, 88, 110, 110, 95, 95)):
            self.mark_table.setColumnWidth(_col_idx, _col_w)
        self.mark_table.setMinimumHeight(95)
        self.mark_table.setMaximumHeight(200)
        marks.addWidget(table_frame(self.mark_table, 115, _table_settings, 'marks'))
        batch_layout.addStretch(1)

        self.task_tab = W.QWidget()
        tabs.addTab(self.task_tab, '任务运行')
        task_layout = W.QVBoxLayout(self.task_tab)
        self.ignore_measurement_failure = W.QCheckBox('忽略测量失败')
        self.ignore_measurement_failure.setEnabled(False)
        self.ignore_measurement_failure.setToolTip('勾选时跳过有芯片测量失败的封装。不勾选时采用失败行填写的 X/Y 偏移与旋转角。')
        self.omit_error_packages = W.QCheckBox('不输出失效封装')
        self.omit_error_packages.setChecked(False)
        self.omit_error_packages.setToolTip('勾选后，存在 ERROR 或 FAIL 的封装直接不输出到最终结果 OAS 中（该封装位留空），任务表仍完整保留记录。')
        self.create_cells = W.QCheckBox('结果自动建Cell')
        self.create_cells.setChecked(False)
        self.create_cells.setToolTip('勾选时每个封装建一个 Cell，并在其中引用已压缩或共享的公共图形。关闭时直接输出到结果顶层。')
        self.compress_output = W.QCheckBox('结果图纸压缩')
        self.compress_output.setChecked(True)
        self.compress_output.setToolTip('G_COMMON 仅存放固定过孔和封装静止图形，不在公共 Cell 中拆分固定 RDL；所有过孔层中完全相同形状的过孔会自动归类嵌套为共享 Cell。')
        self.optimize_drawing = W.QCheckBox('图纸优化')
        self.optimize_drawing.setChecked(True)
        self.optimize_drawing.setToolTip('勾选后按边界关键点保真、斜线两点化与圆弧/曲线均匀化算法优化多边形边界，减小最终图纸体积。')
        task_options = W.QHBoxLayout()
        task_options.addWidget(self.ignore_measurement_failure)
        task_options.addWidget(self.omit_error_packages)
        task_options.addWidget(self.create_cells)
        task_options.addWidget(self.compress_output)
        self.encoding = W.QCheckBox('紧凑编码')
        self.encoding.setChecked(True)
        self.level = W.QSpinBox()
        self.level.setRange(1,9)
        self.level.setValue(6)
        level_label = W.QLabel('压缩等级')
        self.geometry_widgets = (self.optimize_drawing, self.encoding, level_label, self.level)
        for widget in self.geometry_widgets:
            task_options.addWidget(widget)
        task_options.addStretch()
        task_layout.addLayout(task_options)
        self.optimize_params_row = W.QWidget()
        opt_params = W.QHBoxLayout(self.optimize_params_row)
        opt_params.setContentsMargins(0, 0, 0, 0)
        opt_params.addWidget(W.QLabel('图纸优化参数：'))
        opt_params.addWidget(W.QLabel('容差'))
        self.opt_tolerance = W.QDoubleSpinBox()
        self.opt_tolerance.setRange(0.001, 10.0)
        self.opt_tolerance.setDecimals(3)
        self.opt_tolerance.setSingleStep(0.01)
        self.opt_tolerance.setSuffix(' μm')
        self.opt_tolerance.setValue(0.05)
        self.opt_tolerance.setToolTip('优化前后边界最大允许偏移容差（μm）')
        opt_params.addWidget(self.opt_tolerance)
        opt_params.addWidget(W.QLabel('拐角阈值'))
        self.opt_corner_angle = W.QDoubleSpinBox()
        self.opt_corner_angle.setRange(1.0, 179.0)
        self.opt_corner_angle.setDecimals(1)
        self.opt_corner_angle.setSingleStep(1.0)
        self.opt_corner_angle.setSuffix(' °')
        self.opt_corner_angle.setValue(20.0)
        self.opt_corner_angle.setToolTip('转角大于等于此阈值的拐角将被精确保留')
        opt_params.addWidget(self.opt_corner_angle)
        self.opt_arc_uniform = W.QCheckBox('圆弧均匀化')
        self.opt_arc_uniform.setChecked(True)
        self.opt_arc_uniform.setToolTip('对识别出的圆弧段拟合后均匀重采样，减少顶点数')
        opt_params.addWidget(self.opt_arc_uniform)
        self.opt_curve_uniform = W.QCheckBox('曲线均匀化')
        self.opt_curve_uniform.setChecked(True)
        self.opt_curve_uniform.setToolTip('对一般平滑曲线段尝试按等弧长均匀重采样')
        opt_params.addWidget(self.opt_curve_uniform)
        opt_params.addStretch()
        task_layout.addWidget(self.optimize_params_row)
        self.optimize_param_widgets = (self.opt_tolerance, self.opt_corner_angle, self.opt_arc_uniform, self.opt_curve_uniform)
        def _record_create_cells(checked):
            if not self._syncing_create_cells:
                self._create_cells_by_backend[self.current_backend()] = bool(checked)
        self.create_cells.toggled.connect(_record_create_cells)
        def show_options():
            native = self.current_backend() == 'LayerCompensation'
            geom_enabled = self.compress_output.isChecked() and not native
            self.optimize_drawing.setVisible(geom_enabled)
            self.optimize_params_row.setVisible(geom_enabled and self.optimize_drawing.isChecked())
            encoding_visible = native or self.compress_output.isChecked()
            self.encoding.setVisible(encoding_visible)
            for widget in (level_label, self.level):
                widget.setVisible(encoding_visible and self.encoding.isChecked())
        for toggle in (self.compress_output, self.encoding, self.optimize_drawing):
            toggle.toggled.connect(show_options)
        self.show_geometry_options = show_options
        show_options()
        controls = W.QHBoxLayout()
        self.import_button = W.QPushButton('创建任务')
        self.run_button = W.QPushButton('运行 / 继续补算')
        self.stop_button = W.QPushButton('安全停止')
        self.stop_button.setEnabled(False)
        self.live_map_button = W.QPushButton('实时Map显示')
        self.live_map_button.setToolTip('单独弹出窗口实时显示大板全部理论封装边框、有量测边框颜色、处理进度填充图案与 PASS/ERROR/FAIL 状态')
        self.live_map_window = None
        for widget in (self.import_button, self.run_button, self.stop_button, self.live_map_button):
            controls.addWidget(widget)
        task_layout.addLayout(controls)
        self.table = W.QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(list(TASK_TABLE_HEADERS))
        self.table.setEditTriggers(W.QAbstractItemView.EditTrigger.NoEditTriggers if hasattr(W.QAbstractItemView, 'EditTrigger') else W.QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        for col, width in enumerate((120, 150, 160, 280, 140)):
            self.table.setColumnWidth(col, width)
        self.table.setMinimumHeight(150)
        task_layout.addWidget(self.table, 1)
        self.table.cellDoubleClicked.connect(self.show_dies)
        paging = W.QHBoxLayout()
        prev = W.QPushButton('上一页')
        nxt = W.QPushButton('下一页')
        paging.addWidget(prev)
        paging.addWidget(nxt)
        self.filter_fail = W.QCheckBox('筛选FAIL')
        self.filter_error = W.QCheckBox('筛选ERROR')
        paging.addWidget(self.filter_fail)
        paging.addWidget(self.filter_error)
        self.page_label = W.QLabel()
        paging.addWidget(self.page_label)
        paging.addStretch()
        task_layout.addLayout(paging)
        debug = W.QWidget()
        tabs.addTab(debug, '全部IPC命令调试')
        debug_layout = W.QVBoxLayout(debug)
        self.command = W.QComboBox()
        self.command.addItems(list(COMMANDS))
        debug_layout.addWidget(self.command)
        self.args = W.QPlainTextEdit('{}')
        debug_layout.addWidget(self.args, 1)
        self.wait_check = W.QCheckBox('自动等待异步任务完成（取消等待不等于取消服务任务）')
        self.wait_check.setChecked(True)
        debug_layout.addWidget(self.wait_check)
        self.send_button = W.QPushButton('发送命令')
        debug_layout.addWidget(self.send_button)
        self.response = W.QPlainTextEdit()
        self.response.setReadOnly(True)
        debug_layout.addWidget(self.response, 2)
        conversation_tab = W.QWidget()
        self.conversation_tab = conversation_tab
        tabs.addTab(conversation_tab, '实时命令信息')
        conversation_layout = W.QVBoxLayout(conversation_tab)
        conversation_controls = W.QHBoxLayout()
        self.conversation_limit = self.spin(conversation_controls, '保留行数', 100, 10000, 2000)
        self.clear_conversation = W.QPushButton('清空显示')
        conversation_controls.addWidget(self.clear_conversation)
        conversation_layout.addLayout(conversation_controls)
        self.conversation_view = W.QPlainTextEdit()
        self.conversation_view.setReadOnly(True)
        self.conversation_view.setMaximumBlockCount(2000)
        self.conversation_view.setLineWrapMode(getattr(W.QPlainTextEdit,'LineWrapMode',W.QPlainTextEdit).NoWrap)
        self.conversation_colors = ConversationColors(self.conversation_view.document())
        conversation_layout.addWidget(self.conversation_view, 1)
        self.conversation_limit.valueChanged.connect(self.conversation_view.setMaximumBlockCount)
        self.clear_conversation.clicked.connect(self.conversation_view.clear)
        self.conversation_timer = QtCore.QTimer(self)
        self.conversation_timer.setInterval(100)
        self.conversation_timer.timeout.connect(self.flush_conversation)
        conversation_tab.installEventFilter(self)

        self.log_view = W.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(600)
        self.log_view.setMaximumHeight(115)
        self.log_check = W.QCheckBox()
        self.log_check.setToolTip('显示 / 隐藏信息输出')
        self.log_check.setAccessibleName('显示信息输出')
        self.log_view.hide()
        self.log_check.toggled.connect(self.log_view.setVisible)
        layout.addWidget(self.log_view)
        self.progress = ProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        progress_row = W.QHBoxLayout()
        progress_row.addWidget(self.log_check)
        progress_row.addWidget(self.progress, 1)
        layout.addLayout(progress_row)
        self.backend_combo.currentTextChanged.connect(self.on_backend_changed)
        self.backend_dir_button.clicked.connect(self.select_backend_dir)
        self.update_backend_status()
        self.mapping_shared.toggled.connect(self.toggle_mapping)
        self.file_view.currentCellChanged.connect(self.select_mapping)
        self.file_view.itemChanged.connect(self._on_file_item_changed)
        self.folder_button.clicked.connect(self.select_folder)
        self.connect_button.clicked.connect(self.connect_server)
        self.start_button.clicked.connect(self.start_server)
        self.reload_excel_button.clicked.connect(self.reload_excel_files)
        self.add_files.clicked.connect(self.select_files)
        self.remove_files.clicked.connect(self.delete_files)
        self.add_mark_button.clicked.connect(self.add_mark_row)
        self.remove_mark_button.clicked.connect(self.delete_mark_rows)
        self.reload_marks_button.clicked.connect(self.reload_mark_info)
        self.mark_table.itemChanged.connect(self._on_mark_item_changed)
        self.import_button.clicked.connect(self.do_import)
        self.run_button.clicked.connect(self.do_run)
        self.stop_button.clicked.connect(self.stop_work)
        self.live_map_button.clicked.connect(self.open_live_map)
        self.send_button.clicked.connect(self.send)
        self.command.currentTextChanged.connect(self.command_changed)
        prev.clicked.connect(lambda: self.change_page(-1))
        nxt.clicked.connect(lambda: self.change_page(1))
        self.filter_fail.toggled.connect(lambda checked: self.toggle_table_filter('fail', checked))
        self.filter_error.toggled.connect(lambda checked: self.toggle_table_filter('error', checked))
        self.loading_overlay = LoadingOverlay(self, on_cancel=self.stop_work)
        self.apply_initial_tab()
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.refresh_visible_tasks)
        tabs.currentChanged.connect(self._on_tab_changed)
        self.task_table_source = None
        self.task_table_rows = ()
        self.timer.start()

    @staticmethod
    def input_section(parent, label, visible, header_widgets=()):
        check = W.QCheckBox(label)
        content = W.QWidget()
        layout = W.QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        check.setChecked(visible)
        check.toggled.connect(content.setVisible)
        if header_widgets:
            header = W.QHBoxLayout()
            header.setContentsMargins(0, 0, 0, 0)
            header.addWidget(check)
            for widget in header_widgets:
                header.addWidget(widget)
            header.addStretch()
            parent.addLayout(header)
        else:
            parent.addWidget(check)
        parent.addWidget(content)
        content.setVisible(visible)
        return check, layout

    def threshold_row(self, form, label, help_text):
        row = W.QHBoxLayout()
        enabled = W.QCheckBox()
        enabled.setAccessibleName('启用' + label)
        enabled.setToolTip(help_text)
        row.addWidget(enabled)
        fields = []
        for axis, maximum in (('X (μm)', 1e9), ('Y (μm)', 1e9), ('旋转 (°)', 360)):
            row.addWidget(W.QLabel(axis))
            field = W.QDoubleSpinBox()
            field.setRange(0, maximum)
            field.setDecimals(3)
            field.setSingleStep(.1)
            field.setEnabled(False)
            field.setToolTip(help_text)
            row.addWidget(field)
            fields.append(field)
        enabled.toggled.connect(self.sync_bypass_fields)
        form.addRow(label, row)
        self.backend_threshold_widgets = getattr(self, 'backend_threshold_widgets', []) + [
            form.labelForField(row), *[row.itemAt(i).widget() for i in range(row.count())]
        ]
        return enabled, fields

    def path_row(self, form, label, default, pattern, key, save=False, readonly=False, on_pick=None, multi=False):
        row = W.QHBoxLayout()
        initial_value = (
            str(self.settings.value(key, default))
            if (key == 'endpoint' and not (getattr(self, '_workbench_isolated', False) or _is_workbench_session()))
            else str(default)
        )
        edit = W.QLineEdit(initial_value)
        edit.setReadOnly(readonly)
        button = W.QPushButton('浏览…')
        def browse():
            if multi and not save:
                start = str(self.project_root / REALDATA_DIRECTORY / 'Template') if self.project_root is not None else ''
                paths, _ = W.QFileDialog.getOpenFileNames(self, label, start, f'文件 ({pattern});;所有文件 (*)')
                if paths:
                    if on_pick: on_pick(paths)
                    else: edit.setText('; '.join(paths))
                return
            dialog = W.QFileDialog.getSaveFileName if save else W.QFileDialog.getOpenFileName
            path, _ = dialog(self, label, edit.text(), f'文件 ({pattern});;所有文件 (*)')
            if path:
                if on_pick: on_pick(path)
                else: edit.setText(path)
        button.clicked.connect(browse)
        row.addWidget(edit, 1)
        if not readonly:
            row.addWidget(button)
        self.path_buttons = getattr(self, 'path_buttons', []) + [button]
        form.addRow(label, row)
        if key == 'endpoint':
            self.endpoint_widgets = [edit,button,form.labelForField(row)]
            edit.editingFinished.connect(
                lambda: None if (getattr(self, '_workbench_isolated', False) or _is_workbench_session())
                else self.settings.setValue(key, edit.text())
            )
        return edit

    @staticmethod
    def spin(layout, text, low, high, value):
        layout.addWidget(W.QLabel(text))
        spin = W.QSpinBox()
        spin.setRange(low, high)
        spin.setValue(value)
        layout.addWidget(spin)
        return spin

    def show_backend_spinner(self, message, *, cancellable=True):
        if getattr(self, '_closed', False):
            return
        self._backend_spinner_depth = getattr(self, '_backend_spinner_depth', 0) + 1
        self._backend_spinner_active = True
        self.busy(True)
        if not cancellable:
            self.stop_button.setEnabled(False)
        if getattr(self, 'loading_overlay', None) is not None:
            self.loading_overlay.start(message, cancellable=cancellable)

    def hide_backend_spinner(self, *, force=False):
        if force:
            self._backend_spinner_depth = 0
        else:
            self._backend_spinner_depth = max(0, getattr(self, '_backend_spinner_depth', 0) - 1)
            if self._backend_spinner_depth > 0:
                return
        was_active = getattr(self, '_backend_spinner_active', False)
        self._backend_spinner_active = False
        if getattr(self, 'loading_overlay', None) is not None:
            self.loading_overlay.stop()
        if was_active and self.worker is None and not getattr(self, '_closing_backends', False):
            self.busy(False)

    def log(self, message):
        if isinstance(message, dict):
            if 'backend_busy' in message:
                state = message.get('backend_busy')
                if state:
                    self.show_backend_spinner(
                        message.get('text') or '正在处理后端软件，请稍候…',
                        cancellable=(state != 'closing'),
                    )
                else:
                    self.hide_backend_spinner()
                return
            if message.get('import_summary'):
                self.log_view.appendPlainText(time.strftime('%H:%M:%S ') + message['text'])
                self.logger.info('%s', message['text'])
                return
            if message.get('package_count'):
                if 'elapsed_seconds' in message:
                    self.progress.sync_elapsed(message['elapsed_seconds'])
                if message.get('stage'):
                    self._last_stage = message['stage']
                self.progress.package_status(
                    message['current'], message['total'], message['published'],
                    message.get('failed_packages', 0), message.get('error_packages'),
                    stage=message.get('stage'),
                    sealed=message.get('sealed'),
                    min_width_um=message.get('min_width_um'),
                    min_spacing_um=message.get('min_spacing_um'),
                    spec1_packages=message.get('spec1_packages'),
                    show_spec1=message.get('show_spec1'),
                )
                if self._wf_reporter is not None:
                    pct = max(0, min(100, int(round(self.progress.value() / max(1, self.progress.maximum()) * 100))))
                    self._wf_emit_status(
                        'running',
                        progress=pct,
                        stage=str(message.get('stage') or self._last_stage or ''),
                        message=self.progress.detail,
                    )
                return
            if message.get('phase') and self.progress.count_only:
                index, total = message.get('stage_index', 0), message.get('stage_total', 8)
                frac = message.get('stage_fraction', 0.0)
                if message.get('text') and str(message['text']).startswith('['):
                    self._last_stage = str(message['text']).split(' · ')[0]
                self.progress.update_ws(message.get('min_width_um'), message.get('min_spacing_um'))
                if int(index or 0) > 0:
                    comp = message['completed'] if 'completed' in message else self.progress._completed_packages
                    tot = message['total'] if ('completed' in message and message.get('total')) else self.progress._total_packages
                    if 'sealed' in message and message['sealed'] is not None:
                        self.progress._sealed_packages = max(self.progress._sealed_packages, int(message['sealed'] or 0))
                    sld = message['sealed'] if 'sealed' in message else (self.progress._sealed_packages if total == 8 else None)
                    mark = ProgressBar.stage_value(index, total, frac, completed=comp, total=tot, sealed=sld)
                else:
                    # Unstaged advisory phase (e.g. GlobalRunQueue waiting) must NEVER jump the progress bar!
                    mark = self.progress.value()
                suffix = f' · {self.progress.package_label}' if self.progress.package_label else ''
                self.progress.status(f'{message["text"]}{suffix}', max(self.progress.value(), mark), 10000)
                self.log_view.appendPlainText(time.strftime('%H:%M:%S ') + message['text'])
                if self._wf_reporter is not None:
                    pct = max(0, min(100, int(round(self.progress.value() / max(1, self.progress.maximum()) * 100))))
                    self._wf_emit_status(
                        'running',
                        progress=pct,
                        stage=str(self._last_stage or message['text']),
                        message=str(message['text']),
                    )
                return
            if not self.progress.count_only:
                self.progress.status(message.get('text', ''), message.get('current'), message.get('total'))
            now = time.monotonic()
            if now - self.last_log_update >= 1:
                self.last_log_update = now
                text = str(message.get('text', ''))
                self.log_view.appendPlainText(time.strftime('%H:%M:%S ') + text)
                self.logger.info('%s', text)
            return
        text = str(message)
        self.log_view.appendPlainText(time.strftime('%H:%M:%S ') + text)
        if not self.progress.count_only:
            self.progress.status(text)

    def ws_gate_config(self):
        return normalize_ws_gate(dict(
            enabled=self.ws_gate_enabled.isChecked(),
            strategy=self.ws_gate_strategy.currentData() or STRATEGY_NONE,
            width_um=round(self.ws_gate_width.value(), 2),
            spacing_um=round(self.ws_gate_spacing.value(), 2),
            spec1_width_um=round(self.ws_gate_spec1_width.value(), 2),
            spec1_spacing_um=round(self.ws_gate_spec1_spacing.value(), 2),
        ))

    def set_ws_gate_config(self, raw):
        cfg = normalize_ws_gate(raw)
        self.ws_gate_enabled.blockSignals(True)
        self.ws_gate_strategy.blockSignals(True)
        try:
            self.ws_gate_enabled.setChecked(cfg['enabled'])
            idx = self.ws_gate_strategy.findData(cfg['strategy'])
            self.ws_gate_strategy.setCurrentIndex(idx if idx >= 0 else 0)
            self.ws_gate_width.setValue(cfg['width_um'])
            self.ws_gate_spacing.setValue(cfg['spacing_um'])
            self.ws_gate_spec1_width.setValue(cfg['spec1_width_um'])
            self.ws_gate_spec1_spacing.setValue(cfg['spec1_spacing_um'])
        finally:
            self.ws_gate_enabled.blockSignals(False)
            self.ws_gate_strategy.blockSignals(False)
        self.sync_ws_gate_fields()

    def sync_ws_gate_fields(self, *_unused):
        checked = self.ws_gate_enabled.isChecked()
        strategy = self.ws_gate_strategy.currentData() or STRATEGY_NONE
        spec1 = strategy == STRATEGY_SPEC1_FILL_ORIGINAL
        self.ws_gate_params_row.setVisible(checked)
        self.ws_gate_spec1_box.setVisible(checked and spec1)
        active = self.ws_gate_enabled.isEnabled() and checked
        for widget in self.ws_gate_input_widgets:
            widget.setEnabled(active)
        if getattr(self, 'progress', None) is not None and self.worker is None:
            self.progress.set_show_spec1(checked and spec1)

    def sync_bypass_fields(self):
        for check, fields in ((self.bypass_enabled, self.bypass_limits),
                              (self.skip_drc_enabled, self.skip_drc_limits),
                              (self.pose_bin_enabled, self.pose_bin_limits)):
            for field in fields:
                field.setEnabled(check.isEnabled() and check.isChecked())
        self.sync_ws_gate_fields()

    def busy(self, on):
        locked = bool(on or getattr(self, '_backend_spinner_active', False))
        for widget in (self.backend_combo, self.backend_dir_button, self.layer_settings_button, self.connect_button, self.start_button, self.reload_excel_button, self.add_files, self.remove_files,
                       self.folder, self.folder_button, self.import_button, self.run_button, self.send_button,
                       self.command, self.args, self.wait_check,
                       self.endpoint, self.project, self.database, self.output, self.template, self.theory_coords, self.profile,
                       self.add_mark_button, self.remove_mark_button, self.reload_marks_button, self.mark_arc_points, self.mark_table,
                       self.workers, self.memory, self.retries, self.timeout, self.file_view, self.sheet, self.header_row, self.mapping_shared,
                       *self.path_buttons, *self.geometry_widgets, *self.optimize_param_widgets,
                       self.bypass_enabled, self.skip_drc_enabled, self.pose_bin_enabled, self.ws_gate_enabled, self.save_final_map,
                       self.omit_error_packages, self.create_cells, self.compress_output):
            widget.setEnabled(not locked)
        self.sync_bypass_fields()
        self.dies.setEnabled(not locked and not self.measurement and not self.supplement)
        self.ignore_measurement_failure.setEnabled(not locked and bool(self.measurement))
        self.stop_button.setEnabled(locked and not getattr(self, '_closing_backends', False))
        if not locked:
            self.update_backend_status()

    def execute(self, fn, callback=None, failure=None, operation='操作', count_only=False, *,
                base_elapsed=0.0, on_finished=None):
        if self.worker or self.pending_close or getattr(self, '_closing_backends', False) or getattr(self, '_closed', False):
            return False
        self.operation = operation
        self._last_stage = ''
        self.busy(True)
        self.progress.failed = False
        self.progress.begin(base_elapsed=base_elapsed)
        if count_only:
            self.progress.package_status(0, 0, False)
        else:
            self.progress.status(operation + ' · 正在开始', 0, 100)
        worker = Worker(fn, self)
        self.worker = worker
        worker.message.connect(self.log)
        succeeded = False
        result_box = [None]
        def result(value, error):
            nonlocal succeeded
            try:
                if error is not None:
                    raise RuntimeError(error)
                if callback:
                    callback(value)
                succeeded = True
                result_box[0] = value
                self.response.setPlainText(json.dumps(value, ensure_ascii=False, indent=2))
                self.log_view.appendPlainText(time.strftime('%H:%M:%S ') + operation + '完成')
                detail = self.progress.detail if self.progress.detail.startswith(('完成 ·', '导入完成 ·')) else operation + '完成'
                if count_only:
                    self.progress.failed = isinstance(value, dict) and value.get('state') == 'completed_with_errors'
                else:
                    self.progress.status(detail, 100, 100)
            except Exception as exc:
                self.log(str(exc))
                self.logger.error('%s', exc)
                from die_shift_studio.user_errors import describe
                stage_op = self._last_stage or operation
                impact = ('本次批量任务未全部完成，旧输出图纸已保护未覆盖，已完成且封存的封装可继续复用。'
                          if count_only else '本次操作未完成，原有项目文件与输出结果未受破坏。')
                message = describe(stage_op, exc, impact)
                self.response.setPlainText(message)
                self.log_view.appendPlainText(message)
                self.logger.error('%s', message)
                first_line = (message.splitlines() or [str(exc) or '运行失败'])[0]
                self.progress.status('已停止 · ' + first_line)
                self.progress.failed = True
                if not count_only:
                    self.progress.status(first_line + ' · 详情见任务反馈')
                if failure:
                    failure(str(exc))
        worker.done.connect(result)
        def finished():
            self.progress.finish()
            self.worker = None
            self.hide_backend_spinner(force=True)
            self.busy(False)
            self._close_task_ro_conn()
            self._task_last_idle_sig = None
            if not self.pending_close and not getattr(self, '_closed', False) and self.isVisible() and not self.isMinimized() and self.task_tab.isVisible():
                self.refresh(force=True)
            worker.deleteLater()
            if self.pending_close:
                self.close()
            elif on_finished is not None and not getattr(self, '_closed', False):
                ok_flag, val_out = succeeded, result_box[0]
                QtCore.QTimer.singleShot(
                    0,
                    lambda ok=ok_flag, val=val_out: (not self.pending_close and not getattr(self, '_closed', False))
                    and on_finished(ok, val),
                )
        worker.finished.connect(finished)
        worker.start()
        return True

    @staticmethod
    def button_status(button, good):
        color = '#237844' if good else '#b33630'
        button.setStyleSheet(f'QPushButton {{background-color:{color}; color:white; padding:5px; border:1px solid {color}; border-radius:3px}}')
        button.setProperty('connected', good)

    def accept_info(self, info):
        if self.project_root and not project_matches(info, self.project.text()):
            raise ValueError('所选IPC入口属于其他工程，未接管该窗口')
        self.info = info
        endpoint = info.get('endpoint') or self.endpoint.text()
        self.endpoint.setText(endpoint)
        self.bindings[str(Path(endpoint).resolve())] = info.get('instance_id')
        self.button_status(self.connect_button, True)
        self.connect_button.setToolTip(f'连接正常 · ready={info.get("ready")} · 工程={info.get("project")}')
        if info.get('die_count') and not self.measurement:
            self.dies.setValue(info['die_count'])

    def current_backend(self):
        return normalize_backend(self.backend_combo.currentData() or self.backend_combo.currentText())

    def apply_initial_tab(self, initial_tab=None):
        """Switch to the requested initial tab (or Task Run tab when launched from Workbench)."""
        effective = (
            initial_tab.strip().lower()
            if isinstance(initial_tab, str) and initial_tab.strip()
            else (os.environ.get('PLP_WF_INITIAL_TAB') or '').strip().lower()
        )
        if effective:
            if effective in ('task', 'tasks', 'task_run', 'run', '任务运行'):
                self.tabs.setCurrentWidget(self.task_tab)
                return True
            if effective in ('info', 'read', '信息读取') and hasattr(self, 'info_tab'):
                self.tabs.setCurrentWidget(self.info_tab)
                return True
            if effective in ('conversation', 'ipc', '对话与命令') and self.tabs.count() > 2 and self.tabs.isTabEnabled(2):
                self.tabs.setCurrentIndex(2)
                return True
        if _should_open_task_tab():
            self.tabs.setCurrentWidget(self.task_tab)
            return True
        return False

    def set_startup_layer_definition(self, layer_def, folder=None, *, source_path=None):
        """Attach a session-local layer_definition passed via DieShiftWorkbench startup JSON."""
        self._startup_layer_definition = copy.deepcopy(layer_def) if isinstance(layer_def, dict) else None
        if folder is not None:
            try:
                self._startup_layer_def_folder = Path(folder).expanduser().resolve()
            except OSError:
                self._startup_layer_def_folder = None
        else:
            self._startup_layer_def_folder = None
        if source_path is not None:
            try:
                self._startup_layer_def_path = Path(source_path).expanduser().resolve()
            except OSError:
                self._startup_layer_def_path = None
        else:
            self._startup_layer_def_path = None

    def set_startup_compute_overrides(self, overrides, folder=None):
        """Attach session-local compute/compression overrides passed via DieShiftWorkbench startup JSON."""
        self._startup_compute_overrides = copy.deepcopy(overrides) if isinstance(overrides, dict) and overrides else None
        if folder is not None:
            try:
                self._startup_compute_folder = Path(folder).expanduser().resolve()
            except OSError:
                self._startup_compute_folder = None
        else:
            self._startup_compute_folder = None

    def _apply_startup_compute_overrides(self, cur_folder_resolved, *, resuming_frozen=False):
        if self._startup_compute_folder is not None and self._startup_compute_folder != cur_folder_resolved:
            self._startup_compute_overrides = None
            self._startup_compute_folder = None
            return
        overrides = self._startup_compute_overrides
        if not isinstance(overrides, dict) or not overrides:
            return
        if self._startup_compute_folder is None:
            self._startup_compute_folder = cur_folder_resolved
        if resuming_frozen:
            return
        if overrides.get('bypass_limits') is not None:
            for field, value in zip(self.bypass_limits, nominal_limits(overrides['bypass_limits'])):
                field.setValue(value)
        if overrides.get('bypass_enabled') is not None:
            self.bypass_enabled.setChecked(bool(overrides['bypass_enabled']))
        if overrides.get('skip_drc_limits') is not None:
            for field, value in zip(self.skip_drc_limits, nominal_limits(overrides['skip_drc_limits'])):
                field.setValue(value)
        if overrides.get('skip_drc_enabled') is not None:
            self.skip_drc_enabled.setChecked(bool(overrides['skip_drc_enabled']))
        if overrides.get('pose_bin_limits') is not None:
            for field, value in zip(self.pose_bin_limits, normalize_pose_bin_limits(overrides['pose_bin_limits'])):
                field.setValue(value)
        if overrides.get('pose_bin_enabled') is not None:
            self.pose_bin_enabled.setChecked(bool(overrides['pose_bin_enabled']))
        ro = overrides.get('result_options')
        if isinstance(ro, dict):
            if (ro.get('optimize_drawing') is True or ro.get('compact') is True) and not self.compress_output.isChecked():
                self.compress_output.setChecked(True)
            if 'optimize_drawing' in ro:
                self.optimize_drawing.setChecked(bool(ro['optimize_drawing']))
            if 'tolerance_um' in ro:
                self.opt_tolerance.setValue(float(ro['tolerance_um']))
            if 'corner_angle_deg' in ro:
                self.opt_corner_angle.setValue(float(ro['corner_angle_deg']))
            if 'enable_arc_uniform' in ro:
                self.opt_arc_uniform.setChecked(bool(ro['enable_arc_uniform']))
            if 'enable_curve_uniform' in ro:
                self.opt_curve_uniform.setChecked(bool(ro['enable_curve_uniform']))
            if 'compact' in ro:
                self.encoding.setChecked(bool(ro['compact']))
            if 'level' in ro:
                self.level.setValue(int(ro['level']))
        self.sync_bypass_fields()
        self.show_geometry_options()

    def _active_explicit_layer_definition(self):
        if self._startup_layer_definition is not None:
            return self._startup_layer_definition
        txt = self.layer_def_edit.text().strip() if hasattr(self, 'layer_def_edit') else ''
        if txt and '\x00' not in txt:
            try:
                p = Path(txt).expanduser()
                if not p.is_absolute() and self.project_root is not None:
                    p = self.project_root / p
                if p.is_file():
                    return str(p.resolve())
            except (OSError, ValueError):
                pass
        return None

    def _on_layer_def_text_changed(self, text):
        if getattr(self, '_updating_layer_def_ui', False):
            return
        # Any direct user edit or clear supersedes the session startup layer_definition.
        self._startup_layer_definition = None
        self._startup_layer_def_path = None
        if not text.strip() and self.project_root is not None and self.worker is None:
            if self.folder.text() == str(self.project_root) and self.project.text().strip():
                try:
                    self.persist(check_folder=False)
                except (OSError, ValueError):
                    pass
        self._refresh_layer_def_display(log_summary=False)

    def _refresh_layer_def_display(self, *, project_path=None, log_summary=False):
        if not hasattr(self, 'layer_def_status'):
            return
        proj_txt = project_path if project_path is not None else self.project.text().strip()
        try:
            from .layer_def_common import resolve_layer_definition, summarize_layer_definition
            explicit_ld = self._active_explicit_layer_definition()
            ld_obj, ld_src = resolve_layer_definition(
                proj_txt or None,
                explicit_layer_def=explicit_ld,
                project_root=self.project_root,
            )
            ld_sum = summarize_layer_definition(ld_obj)
        except Exception:
            ld_obj, ld_src, ld_sum = None, '', {'total_via_route': 0, 'non_recon_layers': [], 'rows': []}
        mark_row = ld_sum.get('mark_layer') if isinstance(ld_sum, dict) else None
        if ld_sum['total_via_route'] > 0 or mark_row is not None:
            non_rec = ld_sum['non_recon_layers']
            src_tag = f'（来源：{ld_src}）' if ld_src else ''
            mark_tag = ''
            if isinstance(mark_row, dict):
                m_name = mark_row.get('name') or 'G_MARK'
                m_key = f' ({mark_row["layer_key"]})' if mark_row.get('layer_key') else ''
                mark_tag = f' · Mark层 {m_name}{m_key}'
            if ld_sum['total_via_route'] > 0:
                if non_rec:
                    summary = (
                        f'图层定义已就绪{src_tag}：共 {ld_sum["total_via_route"]} 个过孔/线路层，'
                        f'其中 {len(non_rec)} 个不参与重构层（{"、".join(non_rec)}）将自动写入 G_COMMON{mark_tag}'
                    )
                else:
                    summary = f'图层定义已就绪{src_tag}：共 {ld_sum["total_via_route"]} 个过孔/线路层（全部已核验）{mark_tag}'
            else:
                summary = f'图层定义已就绪{src_tag}：已配置 G_MARK 图层（{mark_row.get("name") or "G_MARK"}）'
            lines = [
                f'{r["layer_key"]}  {r["name"] or "-"}  [{r["function"]} / {r["reconstruct"]}]'
                + (f'  补偿 {r["compensation_um"]:+.3f} μm' if r.get('compensation_um') else '')
                for r in ld_sum['rows']
            ]
            if isinstance(mark_row, dict):
                lines.append(f'{mark_row.get("layer_key") or "新层"}  {mark_row.get("name") or "G_MARK"}  [G_MARK]')
            self.layer_def_status.setStyleSheet('QLabel { color: #1e4620; background: #edf7ed; padding: 3px 8px; border-radius: 3px; }')
            self.layer_def_status.setText(summary)
            self.layer_def_status.setToolTip('\n'.join(lines))
            self.layer_def_status.show()
            if log_summary:
                self.log(summary)
        else:
            if proj_txt:
                self.layer_def_status.setStyleSheet('QLabel { color: #6c5200; background: #fff8e1; padding: 3px 8px; border-radius: 3px; }')
                self.layer_def_status.setText('未检测到图层定义（.layerdef.json / 工作台连线 / 工程内嵌），仅输出后端自身导出图层')
                self.layer_def_status.setToolTip('可通过 DieShiftWorkbench「图层定义 → RealDataAnalyze」连线传入，或点击上方「浏览…」选择 .layerdef.json')
                self.layer_def_status.show()
                if log_summary:
                    self.log('未检测到图层定义（.layerdef.json / 启动配置 / 工程内嵌），将仅输出计算后端自身导出的图层')
            else:
                self.layer_def_status.hide()

    def select_layer_definition(self, path):
        if self.project_root is None:
            self.log('请先选择项目文件夹')
            return
        root = self.project_root
        def copy_and_check(stop, progress):
            from .layer_def_common import load_layer_definition_file, summarize_layer_definition
            loaded = load_layer_definition_file(path)
            ld_sum = summarize_layer_definition(loaded)
            targets = copy_inputs(root, [path], stop, 'LayerDef', ('.json',))
            ld_path = layer_definition_file(root, targets[0])
            return dict(path=str(ld_path), summary=ld_sum)
        def done(info):
            self._startup_layer_definition = None
            self._startup_layer_def_path = Path(info['path']).resolve()
            self._updating_layer_def_ui = True
            try:
                self.layer_def_edit.setText(info['path'])
            finally:
                self._updating_layer_def_ui = False
            try:
                self.persist()
            except (OSError, ValueError) as exc:
                self.log(exc)
            self._refresh_layer_def_display(log_summary=True)
        self.execute(copy_and_check, done, operation='导入图层定义文件')

    def set_startup_backend_dirs(self, mapping):
        """Store session-level backend directory hints from startup config without overwriting QSettings."""
        updated = {}
        if isinstance(mapping, dict):
            for key, raw in mapping.items():
                canonical = match_backend_name(key)
                if not canonical or not isinstance(raw, str) or not raw.strip():
                    continue
                updated[canonical] = raw.strip()
        self._startup_backend_dirs = updated
        self.update_backend_status()

    @staticmethod
    def _is_valid_backend_dir(backend, folder):
        if not folder or '\x00' in str(folder):
            return False
        try:
            path = Path(folder).expanduser().resolve()
            if not path.is_dir():
                return False
            resolve_app(backend, path)
            return True
        except (OSError, ValueError, FileNotFoundError):
            return False

    def _current_backend_dir_with_source(self, backend=None):
        name = normalize_backend(backend or self.current_backend())
        isolated = getattr(self, '_workbench_isolated', False) or _is_workbench_session()
        manual = '' if isolated else str(self.settings.value(f'backend/{self.installation_key}/{name}/dir', '') or '').strip()
        if manual and self._is_valid_backend_dir(name, manual):
            return manual, '手动目录'
        startup_dir = str(self._startup_backend_dirs.get(name, '') or '').strip()
        if startup_dir and self._is_valid_backend_dir(name, startup_dir):
            return startup_dir, '工作台目录'
        env_dir = env_backend_dir(name)
        if env_dir and self._is_valid_backend_dir(name, env_dir):
            return env_dir, '工作台目录'
        if not isolated and not manual and name != BACKEND_DIE_SHIFT:
            # Older installations allowed choosing a separately installed
            # DieWarpStudio. Keep that preference when no sibling is present.
            try:
                resolve_app(name)
            except FileNotFoundError:
                legacy = str(self.settings.value(f'backend/{name}/dir', '') or '').strip()
                if legacy:
                    return legacy, '手动目录'
        return '', '自动发现'

    def current_backend_dir(self, backend=None):
        return self._current_backend_dir_with_source(backend)[0]

    def current_backend_root(self, backend=None):
        name = normalize_backend(backend or self.current_backend())
        saved_dir = self.current_backend_dir(name)
        try:
            return resolve_app(name, saved_dir or None).parent
        except FileNotFoundError:
            if saved_dir and Path(saved_dir).expanduser().is_dir():
                return Path(saved_dir).expanduser().resolve()
            return installation()

    def backend_jobs_dir(self, backend=None):
        root = self.current_backend_root(backend)
        jobs = root / 'Jobs'
        return jobs if jobs.is_dir() else root

    def update_backend_status(self):
        backend = self.current_backend()
        local = False
        for widget in self.endpoint_widgets:
            if widget is not None:widget.setVisible(not local)
        self.start_button.setText('读取分层图纸' if local else '启动预演软件')
        self.connect_button.setText('检查工程' if local else '连接状态')
        self.tabs.setTabEnabled(2,not local)
        editable = not local and self.worker is None and not getattr(self, '_backend_spinner_active', False)
        for widget in (self.memory,self.retries,self.timeout):widget.setEnabled(editable)
        self.layer_settings_button.setVisible(False)
        self.backend_dir_button.setVisible(not local)
        for widget in (self.bypass_enabled, self.skip_drc_enabled, self.pose_bin_enabled, self.ws_gate_enabled, self.save_final_map,
                       self.omit_error_packages, self.create_cells, self.compress_output):
            widget.setEnabled(editable)
        self.sync_bypass_fields()
        self.update_supplement_banner()
        native = backend == 'LayerCompensation'
        self.create_cells.setVisible(True)
        self.compress_output.setVisible(not native)
        self.run_button.setText('运行 / 重新计算整板' if native else '运行 / 继续补算')
        self.show_geometry_options()
        saved_dir, source = self._current_backend_dir_with_source(backend)
        display_name = backend_display_name(backend)
        try:
            app = resolve_app(backend, saved_dir or None)
        except FileNotFoundError:
            self.backend_dir_label.setText(f'未自动找到 {display_name}，请点击「选择程序目录」')
            self.backend_dir_label.setToolTip(saved_dir or f'未找到 {display_name} 主程序')
            self.backend_dir_label.setStyleSheet('QLabel { color: #b33630; }')
        else:
            self.backend_dir_label.setText(f'{source}：{app.name} · {app.parent}')
            self.backend_dir_label.setToolTip(str(app))
            self.backend_dir_label.setStyleSheet('QLabel { color: #237844; }')

    def update_supplement_banner(self):
        if not getattr(self, 'supplement_label', None):
            return
        supp = getattr(self, 'supplement', None)
        if not supp:
            if quadrants.is_partitions_only_measurement(getattr(self, 'measurement', None)):
                parts = list((self.measurement or {}).get('partitions') or ())
                part_text = '、'.join(f'Partition{q}' for q in parts) if parts else 'Partition*'
                self.supplement_label.setStyleSheet(
                    'QLabel { color: #8a4b08; background: #fff4e5; padding: 4px 8px; border-radius: 3px; }'
                )
                self.supplement_label.setText(
                    f'无 TransInfo 仅统计模式：当前输入未检测到 TransInfo 坐标换算文件，仅检测到 {part_text} 分区目录。'
                    '启动计算前将弹出警告确认；继续计算后仅逐象限、逐封装统计良率与失效分布并输出良率报表等统计结果，不输出正式 OAS 图纸。'
                )
                self.supplement_label.show()
                return
            self.supplement_label.hide()
            return
        self.supplement_label.setStyleSheet(
            'QLabel { color: #0b5394; background: #e8f1fb; padding: 4px 8px; border-radius: 3px; }'
        )
        err_names = [Path(p).name for p in supp.get('error_files', ())]
        comp_names = [Path(p).name for p in supp.get('compensation_files', ())]
        auto_dis = [Path(p).name for p in supp.get('auto_disabled', ())]
        dis_note = f'（已自动取消勾选多余表格：{", ".join(auto_dis)}）' if auto_dis else ''
        backend = self.current_backend()
        if comp_names and backend == 'DieWarpStudio':
            self.supplement_label.setText(
                f'补充运行模式（方案二→方案三）：已识别 {", ".join(err_names + comp_names)}，'
                f'将以方案二最接近理想刚体位置为基础在 [方案三]DieWarpStudio 中进行扭曲变形，并自动合并 Template 图纸。{dis_note}'
            )
        elif comp_names:
            self.supplement_label.setText(
                f'补充运行模式：已识别 {", ".join(err_names + comp_names)}，'
                f'将使用 {backend_display_name(backend)} 仅补充计算其中 ERROR/FAIL 封装，并自动合并 Template 图纸。{dis_note}'
            )
        else:
            self.supplement_label.setText(
                f'补充运行模式：已识别 {", ".join(err_names)}，'
                f'将使用 {backend_display_name(backend)} 仅补充计算其中 ERROR/FAIL 封装，并自动合并 Template 图纸。{dis_note}'
            )
        self.supplement_label.show()

    def _sync_create_cells_for_backend(self, backend):
        self._syncing_create_cells = True
        try:
            self.create_cells.setChecked(bool(self._create_cells_by_backend.get(normalize_backend(backend), False)))
        finally:
            self._syncing_create_cells = False

    def on_backend_changed(self, text):
        backend = normalize_backend(self.backend_combo.currentData() or text)
        if not (getattr(self, '_workbench_isolated', False) or _is_workbench_session()):
            self.settings.setValue('backend/selected', backend)
        self.endpoint.setText(str(default_endpoint(backend)))
        self.connect_button.setStyleSheet('')
        self.start_button.setStyleSheet('')
        self._sync_create_cells_for_backend(backend)
        self.update_backend_status()

    def select_backend_dir(self):
        backend = self.current_backend()
        display_name = backend_display_name(backend)
        start_dir = self.current_backend_dir(backend) or str(installation().parent)
        chosen = W.QFileDialog.getExistingDirectory(self, f'选择 {display_name} 程序目录', start_dir)
        if not chosen:
            return
        try:
            app = resolve_app(backend, chosen)
        except FileNotFoundError as exc:
            self.log(exc)
            return
        if getattr(self, '_workbench_isolated', False) or _is_workbench_session():
            self._startup_backend_dirs[backend] = str(app.parent)
        else:
            self.settings.setValue(f'backend/{self.installation_key}/{backend}/dir', str(app.parent))
        self.endpoint.setText(str(default_endpoint(backend)))
        self.connect_button.setStyleSheet('')
        self.start_button.setStyleSheet('')
        self.update_backend_status()
        self.log(f'已设置 {display_name} 程序目录：{app.parent}（程序：{app.name}，IPC入口已刷新为 {self.endpoint.text()}）')

    def connect_server(self):
        endpoint = self.endpoint.text()
        backend, app_dir = self.current_backend(), self.current_backend_dir() or None
        self.execute(lambda stop, progress: Transport(endpoint, trace=self.conversation, backend=backend, app_dir=app_dir).request('info', stop=stop),
                     lambda reply: self.accept_info(reply['result']),
                     lambda error: self.button_status(self.connect_button, False), '查询连接状态')

    def linked_project(self, endpoint, project, stop, progress, timeout, output=None, *, exact=False,
                       workers=0, memory_mb=0):
        backend, app_dir = self.current_backend(), self.current_backend_dir() or None
        progress(dict(backend_busy='starting', text=f'正在启动并连接 {backend_display_name(backend)}，请稍候…'))
        try:
            transport, info, launched = connect_instance(project, endpoint, stop, progress, timeout, self.conversation,
                                                         exact=exact, backend=backend, app_dir=app_dir,
                                                         workers=workers, memory_mb=memory_mb)
            from .transport import adopt_linked_backend
            adopt_linked_backend(transport, info)
            if output is not None and not info.get('batch') and not info.get('running'):
                directory = Path(output).parent.parent / "Cache" / "Manual"
                directory.mkdir(parents=True, exist_ok=True)
                transport.request('output.configure', {'output_directory': str(directory)}, stop=stop)
            return dict(info, endpoint=str(transport.endpoint))
        finally:
            progress(dict(backend_busy=None))

    def start_server(self):
        try:
            self.persist()
        except (OSError, ValueError) as exc:
            self.log(exc)
            self.button_status(self.start_button, False)
            return
        endpoint, project, timeout, output = self.endpoint.text(), self.project.text(), self.timeout.value(), self.output.text()
        workers, memory_mb = self.workers.value(), self.memory.value()
        def done(info):
            self.accept_info(info)
            self.button_status(self.start_button, True)
        def failed(error):
            self.button_status(self.start_button, False)
            self.button_status(self.connect_button, False)
        self.execute(lambda stop, progress: self.linked_project(endpoint, project, stop, progress, timeout, output,
                                                                workers=workers, memory_mb=memory_mb),
                     done, failed, '启动 / 联动预演工程')

    def edit_layer_settings(self):
        if self.worker is not None:return
        if not self.project.text():
            self.log('请先选择项目文件夹');return
        from .rigid_settings import edit_settings
        if edit_settings(self,self.project.text()):
            self.info=None
            self.log('分层补偿设置已保存；修改源图纸或层映射后，请校验 Excel 并创建新任务')

    def select_folder(self):
        folder = W.QFileDialog.getExistingDirectory(self, '选择项目文件夹', str(self.backend_jobs_dir()))
        if folder:
            self.open_folder(folder)

    def folder_status(self, valid):
        background = '#dff3e3' if valid else '#f8dddd'
        self.folder.setStyleSheet(f'QLineEdit {{ background-color: {background}; color: #142536; }}')

    def apply_folder_text(self):
        if self.worker or self.pending_close or self.folder_button.hasFocus():
            return
        path = self.folder.text().strip().strip('"').strip()
        if not path:
            self.folder_status(False)
        elif self.project_root is not None and str(self.project_root) == path:
            self.folder_status(True)
        else:
            self.open_folder(path)

    def _has_enabled_measurement_files(self):
        """Return True iff the currently loaded project has at least one enabled existing Excel/CSV input."""
        for entry in self.file_entries():
            if not entry.get('enabled'):
                continue
            raw_path = entry.get('path')
            if raw_path and Path(raw_path).is_file():
                return True
        return False

    def _on_resource_spin_changed(self, key):
        """If the user manually edits workers/memory, let the new value persist instead of baseline."""
        if not getattr(self, '_applying_startup_resources', False):
            self._startup_resource_baseline.pop(key, None)

    def _apply_startup_resource_limits(self, automation):
        """Apply optional Workbench-allocated workers / memory_mb session-locally without clobbering project JSON."""
        if not isinstance(automation, dict):
            return
        applied = []
        self._applying_startup_resources = True
        try:
            raw_workers = automation.get('workers')
            if isinstance(raw_workers, int) and not isinstance(raw_workers, bool) and 1 <= raw_workers <= 64:
                self._startup_resource_baseline['workers'] = self.workers.value()
                self.workers.setValue(raw_workers)
                applied.append(f'并发线程 {raw_workers}')
            raw_mem = automation.get('memory_mb')
            if isinstance(raw_mem, int) and not isinstance(raw_mem, bool) and 128 <= raw_mem <= 1048576:
                self._startup_resource_baseline['memory'] = self.memory.value()
                self.memory.setValue(raw_mem)
                applied.append(f'内存上限 {raw_mem} MB')
        finally:
            self._applying_startup_resources = False
        if applied:
            msg = '已应用启动配置资源上限（仅本次会话生效）：' + '，'.join(applied)
            self.logger.info('%s', msg)
            self.log(msg)

    def configure_workbench_hooks(self, *, status_file=None, result_file=None, cancel_file=None, auto_close_on_error=False):
        """Configure optional DieShiftWorkbench V30+ status/result/cancel/auto-close hooks for GUI runs."""
        self._wf_auto_close_on_error = bool(auto_close_on_error)
        self._wf_result_file = Path(result_file).resolve() if result_file else None
        self._wf_status_file = Path(status_file).resolve() if status_file else None
        if self._wf_status_file is not None:
            # Clear stale terminal status.json left behind by a previous process so DieShiftWorkbench
            # never triggers false auto-close / auto-close-on-error on a freshly launched GUI.
            self._clear_stale_workbench_status_file(self._wf_status_file)
            from .headless import HeadlessStatusReporter
            self._wf_reporter = HeadlessStatusReporter(self._wf_status_file, mode='gui')
        else:
            self._wf_reporter = None
        if self._wf_cancel_timer is not None:
            self._wf_cancel_timer.stop()
            self._wf_cancel_timer = None
        self._wf_cancel_file = Path(cancel_file).resolve() if cancel_file else None
        if self._wf_cancel_file is not None:
            timer = QtCore.QTimer(self)
            timer.setInterval(250)
            timer.timeout.connect(self._poll_workbench_cancel_file)
            timer.start()
            self._wf_cancel_timer = timer

    @staticmethod
    def _clear_stale_workbench_status_file(path):
        try:
            p = Path(path)
            if not p.is_file():
                return
            raw = json.loads(p.read_text(encoding='utf-8-sig', errors='replace'))
            if not isinstance(raw, dict):
                return
            if raw.get('pid') == os.getpid():
                return
            st_state = str(raw.get('state') or '').strip().lower()
            st_status = str(raw.get('status') or '').strip().lower()
            terminal = (
                'failed', 'error', 'aborted', 'fatal', 'crashed',
                'ok', 'success', 'completed', 'completed_with_errors', 'done',
                'cancelled', 'canceled',
            )
            if st_state in terminal or st_status in terminal or raw.get('success') in (True, False):
                p.unlink(missing_ok=True)
        except Exception:
            pass

    def _poll_workbench_cancel_file(self):
        cfile = self._wf_cancel_file
        if cfile is None or self._wf_cancelled or getattr(self, '_closed', False):
            return
        try:
            exists = cfile.exists()
        except OSError:
            return
        if not exists:
            return
        self._wf_cancelled = True
        self._wf_exit_code = 130
        if self._wf_cancel_timer is not None:
            self._wf_cancel_timer.stop()
        msg = f'检测到外部取消文件，正在安全停止并退出：{cfile}'
        self.logger.warning('%s', msg)
        self.log(msg)
        self._wf_emit_status('cancelled', stage='cancelled', message=msg, force=True)
        self._wf_write_result(dict(state='cancelled', message=msg, exit_code=130))
        self.pending_close = True
        if self.worker:
            self.stop_work()
        else:
            QtCore.QTimer.singleShot(0, lambda: (not getattr(self, '_closed', False)) and self.close())

    def _wf_emit_status(self, state, *, progress=None, stage='', message='', outputs=None, errors=None, force=False):
        rep = getattr(self, '_wf_reporter', None)
        if rep is None:
            return
        try:
            rep.update(
                state=state,
                action='gui',
                backend=self.current_backend(),
                progress=progress,
                stage=stage,
                message=message,
                project_folder=str(self.project_root) if self.project_root else self.folder.text().strip(),
                project_file=self.project.text().strip(),
                database=self.database.text().strip(),
                result_path=str(self._wf_result_file) if self._wf_result_file else '',
                outputs=outputs,
                errors=errors,
                force=force,
            )
        except Exception:
            pass

    def _wf_write_result(self, payload):
        rpath = getattr(self, '_wf_result_file', None)
        if rpath is None or not isinstance(payload, dict):
            return
        try:
            from .headless import _atomic_write_json
            _atomic_write_json(rpath, payload)
        except Exception:
            pass

    def _handle_termination_signal(self, sig_name='SIGTERM'):
        if getattr(self, '_closed', False) or getattr(self, '_closing_backends', False):
            return
        self._wf_cancelled = True
        if self._wf_exit_code == 0:
            self._wf_exit_code = 130
        msg = f'收到系统终止信号 {sig_name}，正在安全停止任务并退出…'
        self.logger.warning('%s', msg)
        self.log(msg)
        self._wf_emit_status('cancelled', stage='cancelled', message=msg, force=True)
        self._wf_write_result(dict(state='cancelled', message=msg, exit_code=130))
        self.pending_close = True
        if self.worker:
            self.stop_work()
        else:
            self.close()

    def _run_post_open_automation(self, ok, automation, *, project_loaded=None):
        """Chain optional Workbench V17/V30 startup automation: auto_create_task -> auto_compute_panel -> clean exit."""
        if not isinstance(automation, dict):
            return
        auto_create = bool(automation.get('auto_create_task'))
        auto_compute = bool(automation.get('auto_compute_panel'))
        auto_close_err = bool(automation.get('auto_close_on_error', self._wf_auto_close_on_error))
        loaded = bool(ok) if project_loaded is None else bool(project_loaded)

        def _fail_auto(msg, stage='automation'):
            self.logger.warning('%s', msg)
            self.log(msg)
            self.progress.status(msg)
            self._wf_emit_status('failed', stage=stage, message=msg, errors=[msg], force=True)
            self._wf_write_result(dict(state='error', stage=stage, message=msg, exit_code=1))
            if auto_close_err:
                self._automation_failed = True
                self._wf_exit_code = 1
                self.log('已启用错误自动关闭（auto_close_on_error），正在无弹窗安全退出…')
                QtCore.QTimer.singleShot(0, lambda: (not getattr(self, '_closed', False)) and self.close())

        def _note_interactive_skip(msg):
            """Record a non-fatal interactive startup notice and keep the GUI open for the user."""
            self.logger.info('%s', msg)
            self.log(msg)
            self.progress.status(msg)

        if not auto_create and not auto_compute:
            # In interactive GUI mode without unattended computation, only a hard project-load
            # failure (project_loaded=False) is a fatal error; soft backend link issues keep GUI open.
            if not ok and not loaded and auto_close_err:
                _fail_auto('工程载入失败，按 auto_close_on_error 自动关闭退出。', stage='open_folder')
            return

        if not ok:
            if (not loaded) or auto_compute:
                _fail_auto('自动任务流程已取消：工程载入或后端联动未成功，窗口保持打开供排查。', stage='open_folder')
            else:
                _note_interactive_skip('项目已载入，但后端暂未联动成功；窗口保持打开供手动连接或调整配置。')
            return
        if not auto_create:
            _note_interactive_skip('自动计算整版已跳过：auto_compute_panel 需配合 auto_create_task=true 使用，窗口保持打开。')
            return
        self.tabs.setCurrentWidget(self.task_tab)
        if not self._has_enabled_measurement_files():
            msg = '自动创建任务已跳过：工程目录中未发现可用的测量 Excel/CSV 文件，请手动添加后创建任务。'
            if auto_compute:
                _fail_auto(msg, stage='import')
            else:
                # Workbench unconditionally sets auto_create_task=True on first open even before
                # measurement files are added; in interactive mode this is NOT an error.
                _note_interactive_skip(msg)
            return
        auto_close = bool(automation.get('auto_close_on_finish'))

        def _after_run(run_ok, run_val):
            completed_ok = bool(
                run_ok
                and isinstance(run_val, dict)
                and run_val.get('state') in ('completed', 'completed_with_errors')
            )
            if not completed_ok:
                _fail_auto('自动整版计算未正常完成，窗口保持打开以展示错误信息便于排查。', stage='run')
                return
            is_no_layout_auto = bool(run_val.get('no_layout_output'))
            outputs = dict(
                output_oas='' if is_no_layout_auto else run_val.get('output', ''),
                no_layout_output=is_no_layout_auto,
                compensation_excel=run_val.get('compensation_excel', ''),
                yield_excel=run_val.get('yield_excel', ''),
                txt_maps=list(run_val.get('txt_maps') or []),
                map_image=run_val.get('map_image', ''),
                database=self.database.text().strip(),
            )
            st_state = 'completed' if run_val.get('state') == 'completed' else 'completed_with_errors'
            done_msg = '仅统计良率与失效分布计算完成（未输出图纸）' if is_no_layout_auto else '自动整版计算完成'
            self._wf_emit_status(st_state, progress=100, stage='done', message=done_msg, outputs=outputs, force=True)
            self._wf_write_result(dict(run_val, outputs=outputs, exit_code=0))
            if auto_close:
                self.logger.info('Automated panel run finished (%s); closing window cleanly.', run_val.get('output', '') or run_val.get('yield_excel', ''))
                self.log('仅统计模式计算已完成，统计报表已输出（未输出图纸），正在无弹窗干净退出…' if is_no_layout_auto else '自动整版计算已完成，结果已输出，正在无弹窗干净退出…')
                QtCore.QTimer.singleShot(
                    0,
                    lambda: (not getattr(self, '_closed', False)) and self.close(),
                )
            else:
                self.log('仅统计模式计算已完成，统计报表已输出（未输出图纸，未启用自动关闭，保留窗口）。' if is_no_layout_auto else '自动整版计算已完成，结果已输出（未启用自动关闭，保留窗口）。')

        def _after_import(imp_ok, _imp_val):
            if not imp_ok:
                if auto_compute:
                    _fail_auto('自动创建任务失败，已停止后续自动计算，窗口保持打开供排查。', stage='import')
                else:
                    _note_interactive_skip('自动创建任务未完成，窗口保持打开供核对测量表与参数设置。')
                return
            if not auto_compute:
                # Never emit terminal 'success' / progress=100 after import-only, otherwise
                # DieShiftWorkbench mistakes task import for full panel completion and closes the GUI!
                self.log('自动创建任务已完成，当前停留在「任务运行」页等待人工确认。')
                return
            db_text = self.database.text().strip()
            if not db_text or not Path(db_text).is_file():
                _fail_auto('自动创建任务后未生成有效任务记录，已停止自动计算整版。', stage='import')
                return
            self.log('自动创建任务完成，已按启动配置自动开始计算整版…')
            started_run = self.do_run(suppress_completion_dialog=True, on_finished=_after_run)
            if not started_run:
                _fail_auto('无法自动启动整版计算，请检查任务状态与日志。', stage='run')

        if auto_compute:
            self._wf_emit_status('running', progress=1, stage='import', message='已按启动配置自动创建任务', force=True)
        self.log('已按启动配置自动切换到「任务运行」页并开始创建任务…')
        started_import = self.do_import(on_finished=_after_import)
        if not started_import:
            if auto_compute:
                _fail_auto('无法自动启动任务创建，请检查工程输入与日志。', stage='import')
            else:
                _note_interactive_skip('自动创建任务已跳过，请检查工程输入后手动创建任务。')

    def open_folder(self, folder, link=True, *, automation=None):
        if self.worker:
            return
        self._close_task_ro_conn()
        self._task_last_idle_sig = None
        if self.project_root is not None:
            try:
                self.persist(check_folder=False)
            except (OSError, ValueError) as exc:
                self.log(exc)
                return
        endpoint, timeout = self.endpoint.text(), self.timeout.value()
        open_workers, open_memory = self.workers.value(), self.memory.value()
        backend = self.current_backend()
        self.folder.setText(str(folder))
        accepted = False
        connection_only_error = False
        def load(stop, progress):
            config = load_folder(Path(folder).expanduser(), backend=backend)
            configure_logging(config['workspace'])
            self.conversation.set_root(config['workspace'])
            if Path(config['database']).is_file():
                import sqlite3
                try:
                    meta = read_task_metadata(config['database'])
                    frozen = meta.get('config') or {}
                    eff_fail = meta.get('effective_failed_packages')
                    config['failed_packages'] = (
                        int(eff_fail) if eff_fail is not None
                        else meta.get('display_progress', [0, meta.get('failed_packages', 0)])[1]
                    )
                    config['spec1_packages'] = int(meta.get('spec1_packages', 0) or 0)
                    eff_err = meta.get('effective_error_packages')
                    config['error_packages'] = max(
                        config['failed_packages'],
                        config['spec1_packages'],
                        int(eff_err) if eff_err is not None else meta.get('issue_packages', 0),
                    )
                    config['elapsed_seconds'] = float(meta.get('elapsed_seconds', 0.0) or 0.0)
                    if meta.get('measurement') and meta.get('state') != 'completed':
                        config['resume_skip_failed'] = skips_failed_measurements(meta)
                    if meta.get('state') != 'completed' and frozen.get('project') == config['project']:
                        config['resume_frozen'] = True
                        config['resume_endpoint'] = frozen.get('endpoint')
                        config['resume_options'] = frozen.get('result_options')
                        config['resume_create_cells'] = frozen.get('create_cells',True)
                        config['resume_compress_output'] = frozen.get('compress_output',False)
                        config['resume_omit_error_packages'] = frozen.get('omit_error_packages', False)
                        config['resume_ws_gate'] = frozen.get('ws_gate')
                        config['resume_theory_coords'] = frozen.get('theory_coords', '')
                        config['resume_bypass_limits'] = frozen.get('bypass_limits')
                        config['resume_skip_drc_limits'] = frozen.get('skip_drc_limits')
                        config['resume_pose_bin_limits'] = frozen.get('pose_bin_limits')
                except (OSError, ValueError, sqlite3.Error) as exc:
                    self.logger.warning('读取任务恢复信息失败：%s', exc)
            if link:
                try:
                    resume_endpoint = config.get('resume_endpoint')
                    auto_cfg = automation if isinstance(automation, dict) else {}
                    proj_ctrl = config.get('controls') if isinstance(config.get('controls'), dict) else {}
                    link_workers = int(auto_cfg.get('workers') or proj_ctrl.get('workers') or open_workers or 0)
                    link_memory = int(auto_cfg.get('memory_mb') or proj_ctrl.get('memory_mb') or open_memory or 0)
                    config['info'] = self.linked_project(resume_endpoint or endpoint, config['project'], stop,
                                                         progress, timeout, config['output'], exact=bool(resume_endpoint),
                                                         workers=link_workers, memory_mb=link_memory)
                except Exception as exc:
                    config['connection_error'] = str(exc)
            return config
        def done(config):
            nonlocal accepted
            accepted = True
            self.project_root = Path(config['folder'])
            cur_folder_resolved = self.project_root.resolve()
            if self._startup_layer_def_folder is not None and self._startup_layer_def_folder != cur_folder_resolved:
                self._startup_layer_definition = None
                self._startup_layer_def_folder = None
                self._startup_layer_def_path = None
            elif self._startup_layer_definition is not None and self._startup_layer_def_folder is None:
                self._startup_layer_def_folder = cur_folder_resolved
            self.measurement = config.get('measurement')
            self.supplement = config.get('supplement')
            self.excluded_excel = set(map(Path,config['excluded_excel']))
            self.folder.setText(config['folder'])
            self.folder_status(True)
            self.project.setText(config['project'])
            self.template.setText(config['template'])
            self.theory_coords.setText(
                config['resume_theory_coords'] if 'resume_theory_coords' in config else config.get('theory_coords', '')
            )
            self.database.setText(config['database'])
            self.output.setText(config['output'])
            if config.get('resume_endpoint'):
                self.endpoint.setText(config['resume_endpoint'])
            self.progress.failed_packages = config.get('failed_packages',0)
            self.progress.spec1_packages = config.get('spec1_packages', 0)
            self.progress.error_packages = max(
                self.progress.failed_packages, self.progress.spec1_packages, config.get('error_packages', 0)
            )
            self.progress.sync_elapsed(config.get('elapsed_seconds', 0.0))
            self.progress.refresh_label()
            self.shared_profile = copy.deepcopy(config['profile'])
            self.file_profiles = {entry['path']: copy.deepcopy(entry['profile']) for entry in config['files'] if 'profile' in entry}
            self.mapping_file = None
            self.mapping_mode = config.get('shared_mapping', True)
            self.mapping_shared.blockSignals(True)
            self.mapping_shared.setChecked(self.mapping_mode)
            self.mapping_shared.blockSignals(False)
            self.set_profile(self.shared_profile)
            self.set_files(config['files'])
            self._startup_resource_baseline = {}
            self._applying_startup_resources = True
            try:
                for name, default in (('dies', 3), ('workers', 0), ('memory', 0), ('retries', 3), ('timeout', 0)):
                    getattr(self, name).setValue(int(config['controls'].get(name, default)))
            finally:
                self._applying_startup_resources = False
            self._apply_startup_resource_limits(automation)
            resuming_frozen = bool(config.get('resume_frozen'))
            if resuming_frozen:
                b_vals = nominal_limits(config.get('resume_bypass_limits') or (0, 0, 0))
                for field, value in zip(self.bypass_limits, b_vals):
                    field.setValue(value)
                self.bypass_enabled.setChecked(all(b_vals))
                s_vals = nominal_limits(config.get('resume_skip_drc_limits') or (0, 0, 0))
                for field, value in zip(self.skip_drc_limits, s_vals):
                    field.setValue(value)
                self.skip_drc_enabled.setChecked(all(s_vals))
                pb_vals = normalize_pose_bin_limits(config.get('resume_pose_bin_limits') or (0, 0, 0))
                for field, value in zip(self.pose_bin_limits, pb_vals):
                    field.setValue(value)
                self.pose_bin_enabled.setChecked(is_pose_bin_active(pb_vals))
            else:
                for field, value in zip(self.bypass_limits, nominal_limits(config['controls'].get('bypass_limits',(0,0,0)))):
                    field.setValue(value)
                self.bypass_enabled.setChecked(config['controls'].get('bypass_enabled') is True)
                for field, value in zip(self.skip_drc_limits, nominal_limits(config['controls'].get('skip_drc_limits',(0,0,0)))):
                    field.setValue(value)
                self.skip_drc_enabled.setChecked(config['controls'].get('skip_drc_enabled') is True)
                pb_vals = normalize_pose_bin_limits(config['controls'].get('pose_bin_limits', (0, 0, 0)))
                for field, value in zip(self.pose_bin_limits, pb_vals):
                    field.setValue(value)
                self.pose_bin_enabled.setChecked(config['controls'].get('pose_bin_enabled') is True)
            ws_saved = config['resume_ws_gate'] if 'resume_ws_gate' in config else config['controls'].get('ws_gate')
            self.set_ws_gate_config(ws_saved)
            self.save_final_map.setChecked(config['controls'].get('save_final_map', True) is True)
            self.mark_arc_points.setValue(
                normalize_mark_arc_points(config['controls'].get('mark_arc_points', DEFAULT_MARK_ARC_POINTS))
            )
            self.progress.set_show_spec1(
                is_spec1_strategy(self.ws_gate_config()) or bool(config.get('spec1_packages'))
            )
            _mi = config.get('mark_info') or {}
            self.set_marks(
                config.get('marks', ()),
                customized=bool(config.get('marks_customized', False)),
            )
            for _mw in (_mi.get('warnings') or ()):
                self.log('Mark信息提示 · ' + str(_mw))
            self.ignore_measurement_failure.setChecked(config.get('resume_skip_failed',
                                                                 config['controls'].get('skip_failed_measurements',False) is True))
            self.omit_error_packages.setChecked(config.get('resume_omit_error_packages',
                                                           config['controls'].get('omit_error_packages', False) is True))
            self.create_cells.setChecked(config.get('resume_create_cells',
                                                     config['controls'].get('create_cells') is True))
            self._create_cells_by_backend = {
                BACKEND_DIE_SHIFT: False,
                BACKEND_DIE_WARP: False,
                BACKEND_LAYER: False,
            }
            self._create_cells_by_backend[self.current_backend()] = self.create_cells.isChecked()
            self.compress_output.setChecked(config.get('resume_compress_output',
                                                        config['controls'].get('compress_output',True) is True))
            self.update_supplement_banner()
            if self.supplement and self.supplement.get('auto_disabled'):
                names = '、'.join(Path(p).name for p in self.supplement['auto_disabled'])
                self.log(f'补充运行模式已自动取消勾选多余表格：{names}')
            try:
                from .layer_def_common import (
                    discover_workbench_layer_definition,
                    persist_project_layer_definition,
                )
                synced_ld_path = None
                if self._startup_layer_definition is not None:
                    synced_ld_path = persist_project_layer_definition(
                        self.project_root,
                        self._startup_layer_definition,
                        existing_path=self._startup_layer_def_path,
                    )
                else:
                    wb_ld, _wb_src, wb_path = discover_workbench_layer_definition(project_root=self.project_root)
                    if wb_ld is not None:
                        self.set_startup_layer_definition(wb_ld, self.project_root, source_path=wb_path)
                        synced_ld_path = persist_project_layer_definition(
                            self.project_root, wb_ld, existing_path=wb_path,
                        )
                if synced_ld_path is not None:
                    display_ld_path = str(synced_ld_path)
                elif self._startup_layer_definition is not None:
                    display_ld_path = str(self._startup_layer_def_path) if self._startup_layer_def_path is not None else ''
                else:
                    display_ld_path = config.get('layer_definition_file', '')
                self._updating_layer_def_ui = True
                try:
                    self.layer_def_edit.setText(display_ld_path)
                finally:
                    self._updating_layer_def_ui = False
                self._refresh_layer_def_display(project_path=config['project'], log_summary=True)
            except Exception:
                pass
            resuming = config.get('resume_options') is not None
            options = config.get('resume_options') if resuming else config['controls'].get('result_options', {})
            self.optimize_drawing.setChecked(options.get('optimize_drawing', False if resuming else True))
            self.opt_tolerance.setValue(float(options.get('tolerance_um', 0.05)))
            self.opt_corner_angle.setValue(float(options.get('corner_angle_deg', 20.0)))
            self.opt_arc_uniform.setChecked(options.get('enable_arc_uniform', True))
            self.opt_curve_uniform.setChecked(options.get('enable_curve_uniform', True))
            self.encoding.setChecked(options.get('compact', False if resuming else True))
            self.level.setValue(options.get('level', 6))
            self._apply_startup_compute_overrides(cur_folder_resolved, resuming_frozen=resuming_frozen)
            self.logger = configure_logging(config['workspace'])
            self.page = 0
            self.table.setRowCount(0)
            if not config.get('controls', {}).get('timeout'):
                self.timeout.setValue(0)
            self._refresh_live_map_if_open(force=True, refit=True)
            if config.get('info'):
                self.accept_info(config['info'])
                self.button_status(self.start_button, True)
            elif config.get('connection_error'):
                nonlocal connection_only_error
                connection_only_error = True
                self.button_status(self.connect_button, False)
                self.button_status(self.start_button, False)
                self.logger.error('工程已选择，但联动失败：%s', config['connection_error'])
                raise ValueError('项目已载入，联动失败：' + config['connection_error'])
        def failed(_):
            if not accepted:
                self.folder_status(False)
        post_open = (
            (lambda ok, _val, auto=dict(automation): self._run_post_open_automation(
                ok, auto, project_loaded=(bool(ok) or bool(connection_only_error)),
            ))
            if isinstance(automation, dict) and (
                automation.get('auto_create_task')
                or automation.get('auto_compute_panel')
                or automation.get('auto_close_on_error')
            )
            else None
        )
        self.execute(load, done, failed, operation='载入项目文件夹', on_finished=post_open)

    def set_files(self, files):
        self.capture_mapping()
        self.file_view.blockSignals(True)
        self.file_view.setRowCount(len(files))
        for row, entry in enumerate(files):
            check = W.QTableWidgetItem()
            check.setFlags(getattr(QtCore.Qt, 'ItemFlag', QtCore.Qt).ItemIsEnabled | getattr(QtCore.Qt, 'ItemFlag', QtCore.Qt).ItemIsSelectable | getattr(QtCore.Qt, 'ItemFlag', QtCore.Qt).ItemIsUserCheckable)
            check.setCheckState(getattr(QtCore.Qt, 'CheckState', QtCore.Qt).Checked if entry.get('enabled', True) else getattr(QtCore.Qt, 'CheckState', QtCore.Qt).Unchecked)
            self.file_view.setItem(row, 0, check)
            path = Path(entry['path']).resolve()
            item = W.QTableWidgetItem(str(path.relative_to(self.project_root)) if self.project_root else str(path))
            item.setData(getattr(QtCore.Qt, 'ItemDataRole', QtCore.Qt).UserRole, str(path))
            item.setToolTip(str(path))
            item.setFlags(item.flags() & ~getattr(QtCore.Qt, 'ItemFlag', QtCore.Qt).ItemIsEditable)
            self.file_view.setItem(row, 1, item)
        self.file_view.blockSignals(False)
        if files:
            selected = next((i for i, entry in enumerate(files) if entry['path'] == self.mapping_file), 0)
            self.file_view.setCurrentCell(selected, 1)
        self.select_mapping()

    def file_entries(self):
        self.capture_mapping()
        entries = []
        for row in range(self.file_view.rowCount()):
            path = self.file_view.item(row, 1).data(getattr(QtCore.Qt, 'ItemDataRole', QtCore.Qt).UserRole)
            entry = dict(path=path, enabled=self.file_view.item(row, 0).checkState() == getattr(QtCore.Qt, 'CheckState', QtCore.Qt).Checked)
            if path in self.file_profiles:
                entry['profile'] = copy.deepcopy(self.file_profiles[path])
            entries.append(entry)
        return entries

    def capture_mapping(self):
        if self.mapping_guard:
            return
        value = self.profile_value()
        if self.mapping_mode:
            self.shared_profile = value
        elif self.mapping_file:
            self.file_profiles[self.mapping_file] = value

    def select_mapping(self, *unused):
        if self.mapping_guard:
            return
        self.capture_mapping()
        row = self.file_view.currentRow()
        self.mapping_file = self.file_view.item(row, 1).data(getattr(QtCore.Qt, 'ItemDataRole', QtCore.Qt).UserRole) if row >= 0 and self.file_view.item(row, 1) else None
        value = self.shared_profile if self.mapping_mode else self.file_profiles.get(self.mapping_file, self.shared_profile)
        self.set_profile(value)
        self.sheet.setToolTip('所有Excel共用' if self.mapping_mode else f'当前Excel：{self.mapping_file or "请先选择Excel行"}')

    def toggle_mapping(self, shared):
        self.capture_mapping()
        self.mapping_mode = shared
        if not shared:
            for row in range(self.file_view.rowCount()):
                path = self.file_view.item(row, 1).data(getattr(QtCore.Qt, 'ItemDataRole', QtCore.Qt).UserRole)
                self.file_profiles.setdefault(path, copy.deepcopy(self.shared_profile))
        self.set_profile(self.shared_profile if shared else self.file_profiles.get(self.mapping_file, self.shared_profile))
        self.sheet.setToolTip('所有Excel共用' if shared else f'当前Excel：{self.mapping_file or "请先选择Excel行"}')

    def import_profiles(self, entries):
        self.capture_mapping()
        if self.mapping_mode:
            return None
        return {entry['path']: copy.deepcopy(self.file_profiles.get(entry['path'], self.shared_profile)) for entry in entries if entry['enabled']}

    def set_profile(self, profile):
        self.mapping_guard = True
        self.sheet.setText(profile['sheet'])
        self.header_row.setValue(profile['header_row'])
        fields = HEADINGS if self.measurement else HEADERS
        descriptions = (('整数', '整数', '0 / 1', '全局理论中心X', '全局理论中心Y',
                         '全局实际中心X', '全局实际中心Y', '原始偏移X', '原始偏移Y', '度')
                        if self.measurement else
                        ('文本', '从1起的整数', 'μm', 'μm', '度', 'μm', 'μm', '可选 / μm', '可选 / μm'))
        self.profile.setRowCount(len(fields))
        for row, (field, description) in enumerate(zip(fields, descriptions)):
            for column, text in enumerate((field, profile['columns'].get(field, field), description)):
                item = W.QTableWidgetItem(text)
                if column != 1:
                    item.setFlags(item.flags() & ~getattr(QtCore.Qt, 'ItemFlag', QtCore.Qt).ItemIsEditable)
                self.profile.setItem(row, column, item)
        self.mapping_guard = False

    def profile_value(self):
        columns = {self.profile.item(row, 0).text(): self.profile.item(row, 1).text().strip() for row in range(self.profile.rowCount())}
        return dict(sheet=self.sheet.text().strip(), header_row=self.header_row.value(), columns=columns)

    def geometry_options(self):
        return dict(angle=0, area=0, edge=False, compact=self.encoding.isChecked(),
                    level=self.level.value(), share_fixed_rdl=False,
                    optimize_drawing=self.optimize_drawing.isChecked(),
                    tolerance_um=self.opt_tolerance.value(),
                    corner_angle_deg=self.opt_corner_angle.value(),
                    enable_arc_uniform=self.opt_arc_uniform.isChecked(),
                    enable_curve_uniform=self.opt_curve_uniform.isChecked())

    def _make_mark_shape_combo(self, shape=''):
        combo = _NoWheelComboBox()
        combo.addItems(list(MARK_SHAPES))
        norm = normalize_mark_shape(shape)
        if norm in MARK_SHAPES:
            combo.setCurrentText(norm)
        else:
            combo.setCurrentIndex(-1)
        combo.currentTextChanged.connect(lambda txt, cb=combo: self._on_mark_shape_changed(cb, txt))
        return combo

    def _populate_mark_row(self, row, rec):
        role = getattr(QtCore.Qt, 'ItemDataRole', QtCore.Qt).UserRole
        align = getattr(QtCore.Qt, 'AlignmentFlag', QtCore.Qt)
        flags_enum = getattr(QtCore.Qt, 'ItemFlag', QtCore.Qt)
        norm_shape = normalize_mark_shape(rec.get('shape'))
        vals = (
            str(rec.get('name') or ''),
            norm_shape,
            format_mark_number(rec.get('x_um')),
            format_mark_number(rec.get('y_um')),
            format_mark_number(rec.get('dx_um')),
            format_mark_number(rec.get('dy_um')),
        )
        for c_idx, text in enumerate(vals):
            item = W.QTableWidgetItem(text)
            item.setData(role, text)
            if c_idx == 0 and norm_shape == '多边形' and rec.get('vertices_um'):
                item.setData(role + 1, copy.deepcopy(rec['vertices_um']))
            if c_idx == 1:
                item.setFlags(item.flags() & ~flags_enum.ItemIsEditable)
            elif c_idx >= 2:
                item.setTextAlignment(align.AlignRight | align.AlignVCenter)
            self.mark_table.setItem(row, c_idx, item)
        self.mark_table.setCellWidget(row, 1, self._make_mark_shape_combo(norm_shape))

    def _on_mark_shape_changed(self, combo, text):
        if getattr(self, '_marks_guard', False):
            return
        target_row = -1
        for r_idx in range(self.mark_table.rowCount()):
            if self.mark_table.cellWidget(r_idx, 1) is combo:
                target_row = r_idx
                break
        if target_row < 0:
            return
        norm = normalize_mark_shape(text)
        role = getattr(QtCore.Qt, 'ItemDataRole', QtCore.Qt).UserRole
        self._marks_guard = True
        try:
            it_shape = self.mark_table.item(target_row, 1)
            if it_shape is not None:
                it_shape.setText(norm)
                it_shape.setData(role, norm)
            if norm != '多边形':
                it_name = self.mark_table.item(target_row, 0)
                if it_name is not None:
                    it_name.setData(role + 1, None)
        finally:
            self._marks_guard = False
        self._marks_customized = True
        if self.project_root is not None and self.worker is None and self.folder.text() == str(self.project_root) and self.project.text().strip():
            try:
                self.persist(check_folder=False)
            except (OSError, ValueError):
                pass

    def set_marks(self, marks, *, summary='', customized=False):
        """Populate the 6-column editable Mark table from normalized Mark dicts."""
        _ = summary
        self._marks_guard = True
        self._marks_customized = bool(customized)
        try:
            normalized = normalize_mark_list(marks)
            self.mark_table.setRowCount(0)
            self.mark_table.setRowCount(len(normalized))
            for r_idx, rec in enumerate(normalized):
                self._populate_mark_row(r_idx, rec)
        finally:
            self._marks_guard = False

    def mark_entries(self):
        """Read all Mark rows currently shown in ``self.mark_table`` into canonical dicts."""
        role = getattr(QtCore.Qt, 'ItemDataRole', QtCore.Qt).UserRole
        raw = []
        for r_idx in range(self.mark_table.rowCount()):
            def _cell(c_idx):
                it = self.mark_table.item(r_idx, c_idx)
                return it.text().strip() if it is not None else ''
            combo = self.mark_table.cellWidget(r_idx, 1)
            if isinstance(combo, W.QComboBox):
                shape_val = combo.currentText().strip() if combo.currentIndex() >= 0 else ''
            else:
                shape_val = _cell(1)
            entry = dict(
                name=_cell(0),
                shape=shape_val,
                x_um=_cell(2),
                y_um=_cell(3),
                dx_um=_cell(4),
                dy_um=_cell(5),
            )
            it0 = self.mark_table.item(r_idx, 0)
            verts = it0.data(role + 1) if it0 is not None else None
            if verts and normalize_mark_shape(shape_val) == '多边形':
                entry['vertices_um'] = copy.deepcopy(verts)
            raw.append(entry)
        return normalize_mark_list(raw)

    def _on_mark_item_changed(self, item):
        if getattr(self, '_marks_guard', False) or item is None:
            return
        col = item.column()
        if col == 1:
            return
        role = getattr(QtCore.Qt, 'ItemDataRole', QtCore.Qt).UserRole
        text = item.text().strip()
        prev = str(item.data(role) or '')
        if col >= 2:
            if text:
                try:
                    val = float(text)
                    import math as _math
                    if not _math.isfinite(val) or (col in (4, 5) and val < 0.0):
                        raise ValueError('invalid')
                except ValueError:
                    self._marks_guard = True
                    try:
                        item.setText(prev)
                    finally:
                        self._marks_guard = False
                    hdr = MARK_TABLE_HEADERS[col] if col < len(MARK_TABLE_HEADERS) else f'列{col + 1}'
                    self.log(f'Mark表格「{hdr}」须为有效数值（DX/DY 不能为负），已恢复原值')
                    return
                formatted = format_mark_number(val)
            else:
                formatted = ''
            self._marks_guard = True
            try:
                if item.text() != formatted:
                    item.setText(formatted)
                item.setData(role, formatted)
            finally:
                self._marks_guard = False
        else:
            self._marks_guard = True
            try:
                if item.text() != text:
                    item.setText(text)
                item.setData(role, text)
            finally:
                self._marks_guard = False
        self._marks_customized = True
        if self.project_root is not None and self.worker is None and self.folder.text() == str(self.project_root) and self.project.text().strip():
            try:
                self.persist(check_folder=False)
            except (OSError, ValueError):
                pass

    def add_mark_row(self):
        """Append one editable blank row to the Mark table and begin editing."""
        self._marks_guard = True
        try:
            row = self.mark_table.rowCount()
            self.mark_table.insertRow(row)
            self._populate_mark_row(row, dict(name='', shape='', x_um=None, y_um=None, dx_um=None, dy_um=None))
        finally:
            self._marks_guard = False
        self.mark_table.setCurrentCell(row, 0)
        first = self.mark_table.item(row, 0)
        if first is not None:
            self.mark_table.editItem(first)

    def delete_mark_rows(self):
        """Remove all currently selected rows from the Mark table."""
        rows = sorted({index.row() for index in self.mark_table.selectedIndexes()}, reverse=True)
        if not rows:
            cur = self.mark_table.currentRow()
            if cur >= 0:
                rows = [cur]
        if not rows:
            return
        self._marks_guard = True
        try:
            for r_idx in rows:
                self.mark_table.removeRow(r_idx)
        finally:
            self._marks_guard = False
        self._marks_customized = True
        if self.project_root is not None and self.worker is None and self.folder.text() == str(self.project_root) and self.project.text().strip():
            try:
                self.persist(check_folder=False)
            except (OSError, ValueError):
                pass

    def reload_mark_info(self):
        """Re-scan input directory MarkPos / MoveMarkPos / coordinate conversion files and refresh table."""
        if self.worker:
            return
        if self.project_root is None:
            self.log('请先选择项目文件夹')
            return
        root = self.project_root
        meas = copy.deepcopy(self.measurement)

        def scan(stop, progress):
            progress(dict(text='正在读取 MarkPos / MoveMarkPos 与坐标换算文件…', current=0, total=1))
            search_dirs = []
            if meas and meas.get('root'):
                search_dirs.append(Path(meas['root']))
            search_dirs.append(root / REALDATA_DIRECTORY / 'Excel')
            leg = root / 'Excel'
            if leg.is_dir():
                search_dirs.append(leg)
            search_dirs.append(root)
            return safe_analyze_panel_marks(search_dirs, project_root=root)

        def done(info):
            self.set_marks(info.get('marks', ()), customized=False)
            try:
                self.persist(check_folder=False)
            except (OSError, ValueError) as exc:
                self.log(exc)
            for w in (info.get('warnings') or ()):
                self.log('Mark信息提示 · ' + str(w))
            if info.get('summary'):
                self.log(info['summary'])
            else:
                self.log('当前输入目录未发现 Mark 相关文件，Mark 表格已清空（计算时将自动跳过添加 Mark 环节，不影响正常计算）')

        self.execute(scan, done, operation='重新解析Mark信息')

    def controls(self):
        return {**{key:getattr(self,key).value() for key in ('dies','workers','memory','retries','timeout')},
                'bypass_limits':[field.value() for field in self.bypass_limits],
                'bypass_enabled':self.bypass_enabled.isChecked(),
                'skip_drc_limits':[field.value() for field in self.skip_drc_limits],
                'skip_drc_enabled':self.skip_drc_enabled.isChecked(),
                'pose_bin_limits':[field.value() for field in self.pose_bin_limits],
                'pose_bin_enabled':self.pose_bin_enabled.isChecked(),
                'ws_gate':self.ws_gate_config(),
                'save_final_map':self.save_final_map.isChecked(),
                'mark_arc_points':self.mark_arc_points.value(),
                'skip_failed_measurements':self.ignore_measurement_failure.isChecked(),
                'omit_error_packages':self.omit_error_packages.isChecked(),
                'create_cells':self.create_cells.isChecked(), 'compress_output':self.compress_output.isChecked(),
                'result_options':self.geometry_options(),
                'backend':self.current_backend(), 'backend_dir':self.current_backend_dir()}

    def persist(self, *, check_folder=True):
        if self.project_root is None:
            raise ValueError('请先选择项目文件夹')
        if check_folder and self.folder.text() != str(self.project_root):
            raise ValueError('请先确认输入的项目文件夹')
        files = self.file_entries()
        profile = copy.deepcopy(self.shared_profile)
        persisted_controls = self.controls()
        for key, orig_val in self._startup_resource_baseline.items():
            persisted_controls[key] = orig_val
        ld_field = self.layer_def_edit.text().strip() if hasattr(self, 'layer_def_edit') else ''
        ld_save_path = None
        if ld_field:
            try:
                ld_save_path = str(layer_definition_file(self.project_root, ld_field))
            except ValueError:
                ld_save_path = None
        marks_out = self.mark_entries() if hasattr(self, 'mark_table') else None
        marks_custom = bool(getattr(self, '_marks_customized', False)) if hasattr(self, 'mark_table') else None
        save_folder(self.project_root, self.project.text(), files, self.database.text(), self.output.text(), profile,
                    persisted_controls, shared_mapping=self.mapping_mode, template=self.template.text().strip(),
                    measurement=self.measurement, excluded_excel=self.excluded_excel,
                    theory_coords=self.theory_coords.text().strip(),
                    layer_definition_file_path=ld_save_path,
                    marks=marks_out, marks_customized=marks_custom)
        return files, profile

    def select_theory_coords(self, path):
        if self.project_root is None:
            self.log('请先选择项目文件夹')
            return
        root = self.project_root
        def copy_and_check(stop, progress):
            from .theory_coords import load_theory_coords_excel
            loaded = load_theory_coords_excel(path, stop=stop, progress=progress)
            targets = copy_inputs(root, [path], stop, 'Excel', ('.xlsx',))
            tc_path = theory_coords_file(root, targets[0])
            return dict(path=str(tc_path), count=loaded['count'], die_count=loaded.get('die_count', 0))
        def done(info):
            self.theory_coords.setText(info['path'])
            try:
                self.persist()
            except (OSError, ValueError) as exc:
                self.log(exc)
            self.log(f'已设置芯片理论位置坐标 Excel：{Path(info["path"]).name}（共 {info["count"]} 颗理论封装）')
            self._refresh_live_map_if_open(force=True, refit=True)
        self.execute(copy_and_check, done, operation='导入芯片理论位置坐标 Excel')

    def _refresh_live_map_if_open(self, *, force=False, refit=False):
        win = getattr(self, 'live_map_window', None)
        if win is not None and win.isVisible() and not win.isMinimized():
            win.refresh_now(force=force, refit=refit)

    def open_live_map(self):
        if getattr(self, 'live_map_window', None) is None:
            from .live_map import LiveMapWindow
            self.live_map_window = LiveMapWindow(
                lambda: (
                    self.database.text().strip(),
                    '' if quadrants.is_partitions_only_measurement(self.measurement) else self.theory_coords.text().strip(),
                ),
                parent=None,
                active_event=self._live_map_active,
                owner=self,
            )
        win = self.live_map_window
        if win.isMinimized() or win.isFullScreen():
            win.showNormal()
        win.show()
        win.ensure_on_screen(shrink_if_needed=True)
        win.raise_()
        win.activateWindow()
        win.refresh_now(force=False)

    def select_template(self, paths):
        if self.project_root is None:
            self.log('请先选择项目文件夹')
            return
        root = self.project_root
        picked = [paths] if isinstance(paths, (str, Path)) else list(paths)
        existing_text = self.template.text().strip()
        def copy(stop, progress):
            targets = copy_inputs(root, picked, stop, 'Template', ('.gds', '.oas', '.oasis'))
            current = []
            if existing_text:
                try:
                    current = template_files(root, existing_text)
                except ValueError:
                    current = []
            for t in targets:
                tp = template_file(root, t)
                if tp not in current:
                    current.append(tp)
            for tp in discover_templates(root):
                if tp not in current:
                    current.append(tp)
            return format_templates_text(current)
        self.execute(copy, self.template.setText, operation='复制项目模板图纸')

    def reload_excel_files(self):
        if self.worker:
            return
        if self.project_root is None:
            self.log('请先选择项目文件夹')
            return
        root = self.project_root
        previous_files = self.file_entries()
        previous_measurement = copy.deepcopy(self.measurement)

        def scan(stop, progress):
            progress(dict(text='重新读取项目文件夹中的 Excel 与模板文件…', current=0, total=1))
            return reload_folder_files(root, previous_files=previous_files, previous_measurement=previous_measurement)

        def done(refreshed):
            old_measurement = bool(self.measurement)
            self.measurement = refreshed['measurement']
            self.supplement = refreshed.get('supplement')
            self.excluded_excel = set()
            self.file_profiles = {entry['path']: copy.deepcopy(entry['profile'])
                                  for entry in refreshed['files'] if 'profile' in entry}
            if bool(self.measurement) != old_measurement:
                self.shared_profile = copy.deepcopy(refreshed['default_profile'])
                self.set_profile(self.shared_profile)
            if (self.measurement or self.supplement) and refreshed['die_count']:
                self.dies.setValue(int(refreshed['die_count']))
            self.dies.setEnabled(not self.measurement and not self.supplement)
            self.ignore_measurement_failure.setEnabled(bool(self.measurement))
            self.set_files(refreshed['files'])
            self.template.setText(refreshed.get('template', ''))
            self.theory_coords.setText(refreshed.get('theory_coords', ''))
            if not self._marks_customized:
                self.set_marks(refreshed.get('marks', ()), customized=False)
            # Reloading from disk supersedes stale in-memory startup layer_definition.
            self._startup_layer_definition = None
            self._startup_layer_def_path = None
            self._updating_layer_def_ui = True
            try:
                self.layer_def_edit.setText(refreshed.get('layer_definition_file', ''))
            finally:
                self._updating_layer_def_ui = False
            self.update_supplement_banner()
            try:
                self.persist()
            except (OSError, ValueError) as exc:
                self.log(exc)
            mode_tag = '（补充运行模式）' if self.supplement else ''
            tpl_tag = f'，模板 {len(refreshed.get("templates") or ())} 个' if refreshed.get('templates') else ''
            tc_tag = f'，理论坐标 {Path(refreshed["theory_coords"]).name}' if refreshed.get('theory_coords') else ''
            ld_tag = f'，图层定义 {Path(refreshed["layer_definition_file"]).name}' if refreshed.get('layer_definition_file') else ''
            self.log(f'已重新读取项目文件{mode_tag}：Excel {len(refreshed["files"])} 个{tpl_tag}{tc_tag}{ld_tag}')
            self._refresh_layer_def_display(log_summary=False)
            self._refresh_live_map_if_open(force=True, refit=True)
            if self.supplement and self.supplement.get('auto_disabled'):
                names = '、'.join(Path(p).name for p in self.supplement['auto_disabled'])
                self.log(f'补充运行模式已自动取消勾选多余表格：{names}')

        self.execute(scan, done, operation='重新读取Excel文件')

    def _on_file_item_changed(self, item):
        if item is None or item.column() != 0 or self.measurement:
            return
        self._refresh_supplement_from_entries(self.file_entries(), auto_dedup=False)

    def _refresh_supplement_from_entries(self, entries, *, auto_dedup=True):
        if self.measurement:
            return entries
        from .supplement import classify_supplement_table, deduplicate_supplement_entries
        auto_disabled = []
        if auto_dedup:
            deduped, auto_disabled = deduplicate_supplement_entries(entries)
            if auto_disabled:
                entries = deduped
                self.set_files(entries)
                names = '、'.join(Path(p).name for p in auto_disabled)
                self.log(f'补充运行模式已自动取消勾选多余表格：{names}')
        error_files = []
        comp_files = []
        for entry in entries:
            if not entry.get('enabled', True):
                continue
            kind = classify_supplement_table(entry['path'])
            if kind == 'error':
                error_files.append(entry['path'])
            elif kind == 'compensation':
                comp_files.append(entry['path'])
        if error_files or comp_files:
            self.supplement = dict(
                mode='supplement',
                error_files=error_files,
                compensation_files=comp_files,
                auto_disabled=auto_disabled,
            )
        else:
            self.supplement = None
        self.dies.setEnabled(
            self.worker is None
            and not getattr(self, '_backend_spinner_active', False)
            and not self.measurement
            and not self.supplement
        )
        self.update_supplement_banner()
        return entries

    def select_files(self):
        if self.project_root is None:
            self.log('请先选择项目文件夹')
            return
        if self.measurement and quadrants.is_quadrant_measurement(self.measurement):
            if quadrants.is_partitions_only_measurement(self.measurement):
                self.log('Partition 分区测量按项目目录发现，请将全部 Partition 目录放入同一输入目录后重新读取或重新选择项目')
            else:
                self.log('四象限测量按项目目录发现，请将全部设备原始文件放入同一数据目录后重新选择项目')
            return
        pattern = '测量表 (*.xlsx *.csv)' if self.measurement else 'Excel / 补偿表 (*.xlsx *.csv)'
        files, _ = W.QFileDialog.getOpenFileNames(self, '添加各DIE测量表或补充输出Excel', str(self.project_root), pattern)
        if not files:
            return
        from .theory_coords import is_theory_coords_excel
        theory_picks = [f for f in files if is_theory_coords_excel(f)]
        meas_picks = [f for f in files if f not in theory_picks]
        entries = self.file_entries()
        existing = {entry['path'] for entry in entries}
        def done(result):
            routed_theory = result.get('theory', [])
            meas_paths = result.get('measurement', [])
            for path in meas_paths:
                self.excluded_excel.discard(Path(path))
                if path not in existing:
                    entries.append(dict(path=path, enabled=True))
                    existing.add(path)
            if routed_theory:
                self.theory_coords.setText(routed_theory[-1])
                self.log(f'检测到所选文件为芯片理论位置坐标 Excel，已自动填入「理论坐标Excel」：{Path(routed_theory[-1]).name}')
                self._refresh_live_map_if_open(force=True, refit=True)
            self.set_files(entries)
            self._refresh_supplement_from_entries(entries)
            self.persist()
        root = self.project_root
        meas_dest = 'Excel'
        meas_suffixes = ('.xlsx', '.csv')
        if self.measurement and meas_picks:
            dies = [path.name for path in folders(self.measurement['root'])]
            name, ok = W.QInputDialog.getItem(self, '选择芯片目录', '芯片名称', dies, 0, False)
            if not ok:
                return
            meas_dest = (Path(self.measurement['root']) / name).relative_to(root / REALDATA_DIRECTORY)
            meas_suffixes = SUFFIXES
        def add(stop, progress):
            out = {'measurement': [], 'theory': []}
            if meas_picks:
                out['measurement'] = copy_inputs(root, meas_picks, stop, meas_dest, meas_suffixes)
            if theory_picks:
                out['theory'] = copy_inputs(root, theory_picks, stop, 'Excel', ('.xlsx',))
            return out
        self.execute(add, done, operation='添加Excel')

    def delete_files(self):
        entries = self.file_entries()
        for row in sorted({index.row() for index in self.file_view.selectedIndexes()}, reverse=True):
            self.excluded_excel.add(Path(entries[row]['path']))
            self.file_view.removeRow(row)
        self._refresh_supplement_from_entries(self.file_entries())
        try:
            self.persist()
        except ValueError as exc:
            self.log(exc)

    def do_import(self, _checked=False, *, on_finished=None):
        self._close_task_ro_conn()
        self._task_last_idle_sig = None
        try:
            files, profile = self.persist()
            workspace = inside(self.project_root, REALDATA_DIRECTORY)
            target = inside(workspace, 'Tasks/measurements.sqlite')
            output = inside(workspace, Path('Output') / f'{self.project_root.name}.oas')
            if target.exists():
                import uuid
                target = target.with_name(target.stem + '_' + time.strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:6] + '.sqlite')
        except (OSError, ValueError) as exc:
            self.log(exc)
            return False
        profiles = self.import_profiles(files)
        files = [entry['path'] for entry in files if entry['enabled']]
        dies, workers, memory_mb = self.dies.value(), self.workers.value(), self.memory.value()
        def done(value):
            if value.get('info'):
                self.accept_info(value.pop('info'))
            self.database.setText(value['database'])
            self.output.setText(str(output))
            self.page = 0
            for warning in value.get('warnings', ()):
                self.log_view.appendPlainText('导入警告 · ' + warning)
            self.persist()
            self._refresh_live_map_if_open(force=True, refit=True)
        project, measurement, supplement = self.project.text(), self.measurement, self.supplement
        skip_failed = self.ignore_measurement_failure.isChecked()
        endpoint, timeout = self.endpoint.text(), self.timeout.value()
        backend, app_dir = self.current_backend(), self.current_backend_dir() or None
        theory_coords_path = self.theory_coords.text().strip() or None
        def prepare(stop, progress):
            from .supplement import classify_supplement_table
            eff_supplement = supplement
            if not eff_supplement and any(classify_supplement_table(p) is not None for p in files):
                eff_supplement = dict(mode='supplement')
            geometry = None
            info = None
            if measurement or eff_supplement:
                info = self.linked_project(endpoint, project, stop, progress, timeout, str(output),
                                           workers=workers, memory_mb=memory_mb)
                geometry = nominal_geometry(info)
            result = import_files(files, target, dies, workers, stop, progress, profile, profiles,
                                  measurement=measurement, project=project, endpoint=endpoint,
                                  geometry=geometry, supplement=eff_supplement,
                                  skip_failed_measurements=skip_failed, backend=backend, app_dir=app_dir,
                                  theory_coords=theory_coords_path)
            if info is not None:
                result['info'] = info
            return result
        return bool(self.execute(prepare, done, operation='校验Excel并创建任务', on_finished=on_finished))

    def _confirm_no_transinfo_run(self, partitions=()):
        """Show warning dialog before starting computation when TransInfo is absent and only Partition* folders exist."""
        parts = [f'Partition{q}' for q in partitions] if partitions else ['Partition*']
        box = W.QMessageBox(self)
        box.setIcon(W.QMessageBox.Icon.Warning)
        box.setWindowTitle('缺少 TransInfo 信息（仅统计良率与失效分布）')
        box.setText(
            f'当前量测输入中未检测到 TransInfo 相关坐标换算信息，仅检测到分区目录：{"、".join(parts)}。'
        )
        box.setInformativeText(
            '由于缺少大板全局坐标换算信息：\n'
            '• 继续计算将逐象限、逐封装完成计算，仅用于查看良率与失效分布；\n'
            '• 本次不会输出正式的 OAS 图纸文件；\n'
            '• 良率报表 Excel、芯片失效检查 Map（TXT）、最终状态 Map 截图及方案二补偿表等已有统计信息将正常输出。\n\n'
            '是否继续计算？'
        )
        continue_btn = box.addButton('继续计算', W.QMessageBox.ButtonRole.AcceptRole)
        cancel_btn = box.addButton('取消', W.QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.exec()
        return box.clickedButton() is continue_btn

    def do_run(self, _checked=False, *, suppress_completion_dialog=False, on_finished=None):
        try:
            self.persist()
        except (OSError, ValueError) as exc:
            self.log(exc)
            return False
        kwargs = dict(database=self.database.text(), endpoint=self.endpoint.text(), project=self.project.text(), output=self.output.text(),
                      template=self.template.text().strip(), theory_coords=self.theory_coords.text().strip(),
                      workers=self.workers.value(), memory_mb=self.memory.value(),
                      retries=self.retries.value(), timeout=self.timeout.value(),
                      bypass_limits=[field.value() for field in self.bypass_limits] if self.bypass_enabled.isChecked() else (0,0,0),
                      skip_drc_limits=[field.value() for field in self.skip_drc_limits] if self.skip_drc_enabled.isChecked() else (0,0,0),
                      pose_bin_limits=[field.value() for field in self.pose_bin_limits] if self.pose_bin_enabled.isChecked() else (0,0,0),
                      ws_gate=self.ws_gate_config(),
                      save_final_map=self.save_final_map.isChecked(),
                      marks=self.mark_entries(),
                      mark_arc_points=self.mark_arc_points.value(),
                      omit_error_packages=self.omit_error_packages.isChecked(),
                      create_cells=self.create_cells.isChecked(),compress_output=self.compress_output.isChecked(),
                      result_options=self.geometry_options(),
                      layer_definition=self._active_explicit_layer_definition(),
                      no_global_queue=getattr(self, '_no_global_queue', None),
                      backend=self.current_backend(), app_dir=self.current_backend_dir() or None)
        if self.current_backend() == 'LayerCompensation':
            kwargs.update(
                create_cells=self.create_cells.isChecked(),
                compress_output=None,
                result_options=dict(compact=self.encoding.isChecked(), level=self.level.value()),
            )
        meta_preview = {}
        try:
            if kwargs['database'] and Path(kwargs['database']).is_file():
                meta_preview = read_task_metadata(kwargs['database'])
        except Exception:
            meta_preview = {}
        no_layout_mode = bool(
            quadrants.is_partitions_only_measurement(self.measurement)
            or meta_preview.get('no_layout_output')
            or quadrants.is_partitions_only_measurement(meta_preview.get('measurement'))
            or (meta_preview.get('config') or {}).get('no_layout_output')
        )
        if no_layout_mode:
            kwargs['no_layout_output'] = True
            parts = (
                (meta_preview.get('board_summary') or {}).get('partitions')
                or (self.measurement or {}).get('partitions')
                or (meta_preview.get('measurement') or {}).get('partitions')
                or ()
            )
            if suppress_completion_dialog:
                self.log('警告：未检测到 TransInfo 信息，仅包含 Partition 分区目录；已按仅统计良率与失效分布模式继续，不输出正式 OAS 图纸')
            else:
                if not self._confirm_no_transinfo_run(parts):
                    self.log('已取消启动计算：当前量测输入缺少 TransInfo 坐标换算信息')
                    return False
                self.log('已确认在无 TransInfo 模式下继续计算：将逐象限、逐封装计算并输出良率报表与失效分布，不输出正式 OAS 图纸')
        entries = self.file_entries()
        selected = sorted(p['path'] for p in entries if p['enabled'])
        profile = copy.deepcopy(self.shared_profile)
        profiles = self.import_profiles(entries) or {}
        def run(stop, progress):
            meta = read_task_metadata(kwargs['database'])
            frozen = meta.get('config') or {}
            completed, disp_failed = meta.get('display_progress',[0,0])
            eff_fail = meta.get('effective_failed_packages')
            failed = int(eff_fail) if eff_fail is not None else disp_failed
            spec1 = int(meta.get('spec1_packages', 0) or 0)
            eff_err = meta.get('effective_error_packages')
            errors = max(failed, spec1, int(eff_err) if eff_err is not None else meta.get('issue_packages', 0))
            active_ws = (
                frozen.get('ws_gate')
                if (frozen and frozen.get('project') == kwargs['project'] and meta.get('state') != 'completed')
                else kwargs.get('ws_gate')
            )
            saved_ws = meta.get('min_ws')
            mw = saved_ws[0] if isinstance(saved_ws, list) and len(saved_ws) == 2 else None
            ms = saved_ws[1] if isinstance(saved_ws, list) and len(saved_ws) == 2 else None
            is_layer_backend = kwargs.get('backend') == 'LayerCompensation'
            stage_total = 6 if is_layer_backend else 8
            if is_layer_backend:
                # LayerRunner always recomputes the entire panel from 0 (never resumes prior display_progress).
                progress(dict(current=0, sealed=0,
                              total=meta.get('count', 0), package_count=True, published=False,
                              stage=f'[1/{stage_total}] 核对配置与输入',
                              failed_packages=0, error_packages=0,
                              spec1_packages=0, show_spec1=is_spec1_strategy(active_ws)))
            else:
                prior_sealed = int(meta.get('local_bypass_count', 0) or 0) + sum(
                    seg.get('logical_cells', seg.get('receipt', {}).get('cells', 0))
                    for seg in (meta.get('sealed_segments') or [])
                )
                progress(dict(current=max(completed, prior_sealed), sealed=prior_sealed,
                              total=meta.get('count', 0), package_count=True, published=False,
                              stage=f'[1/{stage_total}] 核对配置与输入',
                              failed_packages=failed, error_packages=errors,
                              spec1_packages=spec1, show_spec1=is_spec1_strategy(active_ws),
                              min_width_um=mw, min_spacing_um=ms))
            is_supp_task = bool(isinstance(meta.get('supplement'), dict) and meta['supplement'].get('mode') == 'supplement')
            if is_supp_task:
                if selected != sorted(p['path'] for p in meta.get('sources', [])) or self_die != meta.get('die_count'):
                    raise ValueError('补充模式所选 Excel 或 DIE 数量与任务记录不符，请先创建新任务')
            elif (selected != sorted(p['path'] for p in meta.get('sources', [])) or profile != meta.get('profile')
                    or profiles != meta.get('profiles', {}) or self_die != meta.get('die_count')
                    or measurement != meta.get('measurement')
                    or (measurement and skip_failed != skips_failed_measurements(meta))):
                raise ValueError('Excel勾选、列映射、DIE数量或测量失败选项与任务记录不符，请先创建新任务')
            from .storage import sha256
            inputs = [*meta.get('sources', []), *meta.get('coordinate_sources', [])]
            for index, source in enumerate(inputs, 1):
                progress(dict(phase=True, stage_index=1, stage_total=stage_total,
                              stage_fraction=(index - 1) / max(1, len(inputs)),
                              text=f'[1/{stage_total}] 核对配置与输入 · 核对测量输入 {index}/{len(inputs)} · {Path(source["path"]).name}'))
                if sha256(source['path'], stop) != source['sha256']:
                    raise ValueError('测量输入已修改，请先校验并创建新任务')
            if frozen and frozen.get('project') == kwargs['project']:
                if frozen.get('endpoint'):
                    kwargs['endpoint'] = frozen['endpoint']
                if frozen.get('no_layout_output'):
                    kwargs['no_layout_output'] = True
                if meta.get('state') != 'completed':
                    kwargs['create_cells'] = frozen.get('create_cells', True)
                    kwargs['omit_error_packages'] = frozen.get('omit_error_packages', False)
                    kwargs['compress_output'] = frozen.get('compress_output')
                    if 'result_options' in frozen:
                        kwargs['result_options'] = frozen['result_options']
                    kwargs['bypass_limits'] = frozen.get('bypass_limits', (0, 0, 0))
                    kwargs['skip_drc_limits'] = frozen.get('skip_drc_limits', (0, 0, 0))
                    kwargs['pose_bin_limits'] = frozen.get('pose_bin_limits', (0, 0, 0))
                    kwargs['ws_gate'] = frozen.get('ws_gate')
                    if 'templates' in frozen:
                        kwargs['templates'] = frozen['templates']
                        kwargs['template'] = format_templates_text(frozen['templates'])
                    else:
                        kwargs['template'] = frozen.get('template', '')
                    kwargs['theory_coords'] = frozen.get('theory_coords', '')
                elif 'compress_output' not in frozen and not kwargs['compress_output']:
                    kwargs['compress_output'] = None
            return Runner(**kwargs, stop=stop, progress=progress, trace=self.conversation,
                          track_running_state=self._live_map_active).run()
        self_die = self.dies.value()
        measurement = self.measurement
        skip_failed = self.ignore_measurement_failure.isChecked()
        def done(value):
            if not isinstance(value, dict) or value.get('state') not in ('completed', 'completed_with_errors') or self.pending_close:
                return
            is_no_layout = bool(value.get('no_layout_output') or no_layout_mode)
            outputs = dict(
                output_oas='' if is_no_layout else value.get('output', ''),
                no_layout_output=is_no_layout,
                compensation_excel=value.get('compensation_excel', ''),
                yield_excel=value.get('yield_excel', ''),
                txt_maps=list(value.get('txt_maps') or []),
                map_image=value.get('map_image', ''),
                database=self.database.text().strip(),
            )
            st_state = 'completed' if value.get('state') == 'completed' else 'completed_with_errors'
            done_msg = '仅统计良率与失效分布计算完成（未输出图纸）' if is_no_layout else '整版计算完成'
            self._wf_emit_status(st_state, progress=100, stage='done', message=done_msg, outputs=outputs, force=True)
            self._wf_write_result(dict(value, outputs=outputs, exit_code=0))
            if suppress_completion_dialog:
                if is_no_layout:
                    y_str = value.get('yield_excel') or str(Path(kwargs['output']).parent)
                    self.logger.info('Automated report-only batch completed without modal dialog: %s (state=%s)', y_str, value.get('state'))
                    self.log(f'仅统计模式计算完成（未输出正式 OAS 图纸）· 良率报表：{y_str}')
                else:
                    out_str = value.get('output', '')
                    self.logger.info('Automated batch completed without modal dialog: %s (state=%s)', out_str, value.get('state'))
                    self.log(f'最终 OAS 已保存：{out_str}')
                return
            if value.get('state') != 'completed':
                return
            if self.completion_dialog is None:
                dialog = W.QDialog(self)
                dialog.setWindowTitle('任务完成')
                dialog.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
                layout = W.QVBoxLayout(dialog)
                self.completion_summary = W.QLabel('最终 OAS 已保存')
                layout.addWidget(self.completion_summary)
                output_path = W.QLineEdit()
                output_path.setReadOnly(True)
                output_path.setMinimumWidth(340)
                layout.addWidget(output_path)
                buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok)
                buttons.button(W.QDialogButtonBox.StandardButton.Ok).setText('确定')
                buttons.accepted.connect(dialog.accept)
                layout.addWidget(buttons)
                self.completion_dialog = dialog
                self.completion_path = output_path
            if is_no_layout:
                self.completion_dialog.setWindowTitle('统计计算完成（未输出图纸）')
                display_target = value.get('yield_excel') or str(Path(kwargs['output']).parent)
                self.completion_path.setText(display_target)
                total = (value.get('chip_summary') or {}).get('packages') or value.get('packages', 0)
                failed = value.get('failed_packages', 0)
                spec1 = value.get('spec1_packages', 0)
                errors = max(failed, spec1, value.get('issue_packages', 0))
                spec1_part = f' / 超规格1 {spec1}' if spec1 else ''
                maps_cnt = len(value.get('txt_maps') or ())
                comp_note = '、*_compensation.xlsx' if value.get('compensation_excel') else ''
                self.completion_summary.setText(
                    f'已完成逐象限、逐封装计算（缺少 TransInfo，未输出正式 OAS 图纸）\n'
                    f'PASS {max(0, total - errors)} / ERROR {errors} / FAIL {failed}{spec1_part}\n'
                    f'已输出良率报表 Excel、芯片失效检查 Map（{maps_cnt} 份）{comp_note} 等统计结果。'
                )
            else:
                self.completion_dialog.setWindowTitle('任务完成')
                self.completion_path.setText(value['output'])
                if self.current_backend() == 'LayerCompensation':
                    total=value.get('chip_summary',{}).get('packages',0);failed=value.get('failed_packages',0)
                    spec1=value.get('spec1_packages',0)
                    errors=max(failed, spec1, value.get('issue_packages', 0))
                    spec1_part = f' / 超规格1(原始图形) {spec1}' if spec1 else ''
                    if kwargs.get('omit_error_packages'):
                        detail_line = '未达标封装已按「不输出失效封装」在最终 OAS 中留空（超规格1已填原始图形；详见任务表、良率报表与 *_compensation.xlsx）。'
                    else:
                        detail_line = '未达标封装保留搜索到的最接近补偿方案，并标注 FAIL / ERROR。'
                    self.completion_summary.setText(f'最终 OAS 已保存 · PASS {max(0,total-errors)} / ERROR {errors} / FAIL {failed}{spec1_part}\n{detail_line}')
                else:
                    self.completion_summary.setText('最终 OAS 已保存')
            self.completion_dialog.show()
        prior_elapsed = 0.0
        try:
            if meta_preview and meta_preview.get('state') != 'completed':
                prior_elapsed = float(meta_preview.get('elapsed_seconds', 0.0) or 0.0)
        except Exception:
            prior_elapsed = 0.0
        op_name = '批量计算与良率统计（不输出图纸）' if no_layout_mode else '批量计算与OAS输出'
        return bool(self.execute(run, done, operation=op_name, count_only=True,
                                 base_elapsed=prior_elapsed, on_finished=on_finished))

    def command_changed(self, command):
        args = dict(COMMANDS[command])
        if command=='batch.begin' and self.current_backend()=='LayerCompensation':args['output_policy']='retain_best_candidate'
        if command == 'project.open':
            args['path'] = self.project.text()
        if command == 'output.configure':
            if self.project_root is not None:
                args['output_directory'] = str(self.project_root / REALDATA_DIRECTORY / 'Cache' / 'Manual')
            args.update(max_threads=self.workers.value(), max_memory_mb=self.memory.value())
        if command in ('preview.submit', 'batch.submit'):
            args['dies'] = [dict(die=i + 1, dx_um=0, dy_um=0, angle_deg=0) for i in range(self.dies.value())]
        if command=='batch.begin' and self.template.text().strip():
            args['template_path']=self.template.text().strip()
        if command in ('batch.submit', 'batch.end'):
            args['batch_id'] = getattr(self, 'manual_batch', '')
        if command in ('task.get','task.issues'):
            args['task_id'] = getattr(self, 'manual_task', '')
        self.args.setPlainText(json.dumps(args, ensure_ascii=False, indent=2))

    def send(self):
        command = self.command.currentText()
        if command == 'app.start':
            self.start_server()
            return
        try:
            args = json.loads(self.args.toPlainText())
            if not isinstance(args, dict):
                raise ValueError('args须为JSON对象')
        except ValueError as exc:
            self.log(str(exc))
            return
        try:
            if command == 'project.open':
                if self.project_root is None:
                    raise ValueError('请先选择项目文件夹')
                args['path'] = str(inside(self.project_root, args['path']))
            if command == 'output.configure':
                if self.project_root is None:
                    raise ValueError('请先选择项目文件夹')
                cache = inside(self.project_root, f'{REALDATA_DIRECTORY}/Cache')
                directory = inside(cache, args['output_directory'])
                directory.mkdir(parents=True, exist_ok=True)
                args['output_directory'] = str(directory)
        except (OSError, ValueError) as exc:
            self.log(exc)
            return
        if command=='batch.begin' and args.get('template_path'):
            try:
                if self.project_root is None:
                    raise ValueError('请先选择项目文件夹')
                args['template_path']=str(template_file(self.project_root,args['template_path']))
            except (ValueError,OSError) as exc:
                self.log(exc)
                return
        endpoint, should_wait, timeout = self.endpoint.text(), self.wait_check.isChecked(), self.timeout.value()
        backend, app_dir = self.current_backend(), self.current_backend_dir() or None
        bound_instance = self.bindings.get(str(Path(endpoint).resolve()))
        expected_project = self.project.text()
        def send(stop, progress):
            if command=='batch.begin' and args.get('template_path') and 'template_sha256' not in args:
                from .storage import sha256
                args['template_sha256']=sha256(args['template_path'],stop)
            t = Transport(endpoint, trace=self.conversation, expected_instance=bound_instance, backend=backend, app_dir=app_dir)
            if command not in ('ping', 'info', 'task.get', 'task.issues'):
                if not expected_project:
                    raise ValueError('请先选择项目文件夹')
                info = t.request('info', stop=stop)['result']
                if not project_matches(info, expected_project) and not (command == 'project.open' and not info.get('project')):
                    raise ValueError('实例工程已变化，未发送命令')
                t.expected_instance = info.get('instance_id')
            busy_kind = 'starting' if command == 'app.start' else ('closing' if command == 'app.shutdown' else None)
            if busy_kind:
                action_label = '启动' if busy_kind == 'starting' else '关闭'
                progress(dict(backend_busy=busy_kind, text=f'正在{action_label} {backend_display_name(backend)}，请稍候…'))
            try:
                response = t.request(command, args, stop=stop)
                if should_wait and response.get('task_id'):
                    response = dict(response, completed_result=t.wait_task(response['task_id'], stop, timeout, progress=progress))
                return response
            finally:
                if busy_kind:
                    progress(dict(backend_busy=None))
        def done(response):
            if command == 'project.open':
                self.project.setText(args['path'])
            if command == 'app.shutdown':
                self.button_status(self.connect_button, False)
                self.button_status(self.start_button, False)
            if response.get('task_id'):
                self.manual_task = response['task_id']
            if response.get('result', {}).get('batch_id'):
                self.manual_batch = response['result']['batch_id']
        self.execute(send, done)

    def stop_work(self):
        if self.worker:
            self.worker.stop.set()
            self.log('已请求停止；批量运行将取消自己的批次，等待安全点')

    def change_page(self, step):
        self.page = max(0, self.page + step)
        self.refresh(force=True)

    def toggle_table_filter(self, kind, checked):
        if checked:
            other = self.filter_error if kind == 'fail' else self.filter_fail
            if other.isChecked():
                other.blockSignals(True)
                other.setChecked(False)
                other.blockSignals(False)
        self.page = 0
        self.refresh(force=True)

    def _table_filter_mode(self):
        if self.filter_fail.isChecked():
            return 'fail'
        if self.filter_error.isChecked():
            return 'error'
        return ''

    @staticmethod
    def _package_center_offset(meta):
        return package_center_offset(meta)

    @staticmethod
    def _format_coord(payload_data, offset):
        return format_package_coord(payload_data, offset)

    @staticmethod
    def _db_file_sig(path):
        """Zero-handle filesystem signature (db + wal) so idle GUI never holds Windows file locks."""
        try:
            resolved = path.resolve()
            st = resolved.stat()
            wal = Path(str(resolved) + '-wal')
            try:
                wst = wal.stat()
                wkey = (wst.st_size, wst.st_mtime_ns)
            except OSError:
                wkey = None
            return (str(resolved), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, wkey)
        except OSError:
            return None

    def _close_task_ro_conn(self):
        conn = getattr(self, '_task_ro_conn', None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._task_ro_conn = None
            self._task_ro_ident = None
            self._task_ro_data_version = None

    def _ensure_task_ro_conn(self, path):
        import sqlite3
        try:
            st = path.stat()
            ident = (str(path.resolve()), st.st_dev, st.st_ino)
        except OSError:
            self._close_task_ro_conn()
            return None, None
        if self._task_ro_conn is not None and self._task_ro_ident == ident:
            return self._task_ro_conn, ident
        self._close_task_ro_conn()
        conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.05)
        conn.execute('pragma query_only=ON')
        self._task_ro_conn = conn
        self._task_ro_ident = ident
        self._task_ro_data_version = None
        return conn, ident

    def _on_tab_changed(self, *_unused):
        if not self.isVisible() or self.isMinimized() or not self.task_tab.isVisible():
            self._close_task_ro_conn()
            return
        # Switching directly to Task Run tab refreshes immediately without waiting for periodic throttle.
        self.refresh(force=True)

    def refresh_visible_tasks(self, *_unused):
        if not self.isVisible() or self.isMinimized() or not self.task_tab.isVisible():
            self._close_task_ro_conn()
            return
        if self.worker is not None:
            filter_mode = self._table_filter_mode()
            min_gap = 3.0 if (filter_mode and self._task_last_total > 2000) else 1.5
            if time.monotonic() - self._task_last_refresh_mono < min_gap:
                return
        self.refresh(force=False)

    def refresh(self, *, force=True):
        path = Path(self.database.text())
        if not path.is_file():
            self._close_task_ro_conn()
            self._task_last_idle_sig = None
            self._task_last_query_key = None
            self._task_last_total = 0
            self.task_table_source = None
            self.task_table_rows = ()
            self.table.setRowCount(0)
            self.page_label.clear()
            return
        # During an active worker run, keep a persistent RO connection + PRAGMA data_version
        # to catch WAL updates even when Windows NTFS mtime lags. When idle (worker is None),
        # never hold an open SQLite handle so Windows can freely delete/archive the DB and -wal/-shm.
        import sqlite3
        filter_mode = self._table_filter_mode()
        active_run = self.worker is not None
        try:
            if active_run:
                db, ident = self._ensure_task_ro_conn(path)
                if db is None:
                    return
                dv_row = db.execute('pragma data_version').fetchone()
                data_ver = dv_row[0] if dv_row else None
                query_key = (ident, self.page, filter_mode)
                if (not force and data_ver is not None and data_ver == self._task_ro_data_version
                        and query_key == self._task_last_query_key):
                    return
                close_after = False
                idle_sig = None
            else:
                self._close_task_ro_conn()
                idle_sig = self._db_file_sig(path)
                if idle_sig is None:
                    return
                ident = idle_sig[:3]
                query_key = (ident, self.page, filter_mode)
                if not force and idle_sig == self._task_last_idle_sig and query_key == self._task_last_query_key:
                    return
                db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.05)
                db.execute('pragma query_only=ON')
                data_ver = None
                close_after = True
            self._task_last_refresh_mono = time.monotonic()
            try:
                meta = {k: json.loads(v) for k, v in db.execute(
                    "select key,value from meta where key in ('count','die_names','state','skipped_packages',"
                    "'import_warning_count','layer_compensation','board_summary','nominal_geometry','server_info')")}
                total_count = meta.get('count', 0)
                self._task_last_total = int(total_count or 0)
                if filter_mode == 'fail':
                    where = FAIL_FILTER_WHERE
                    count = db.execute(f'select count(*) from packages where {where}').fetchone()[0]
                    self.page = min(self.page, max(0, (count - 1) // 200))
                    rows = db.execute(
                        f"select seq,package,cell,state,coalesce(result,task,''),payload from packages "
                        f"where {where} order by seq limit 200 offset ?",
                        (self.page * 200,)).fetchall()
                elif filter_mode == 'error':
                    where = ERROR_FILTER_WHERE
                    count = db.execute(f'select count(*) from packages where {where}').fetchone()[0]
                    self.page = min(self.page, max(0, (count - 1) // 200))
                    rows = db.execute(
                        f"select seq,package,cell,state,coalesce(result,task,''),payload from packages "
                        f"where {where} order by seq limit 200 offset ?",
                        (self.page * 200,)).fetchall()
                else:
                    count = total_count
                    self.page = min(self.page, max(0, (count - 1) // 200))
                    rows = db.execute(
                        "select seq,package,cell,state,coalesce(result,task,''),payload from packages "
                        "where seq>? order by seq limit 200",
                        (self.page * 200,)).fetchall()
            finally:
                if close_after:
                    try:
                        db.close()
                    except Exception:
                        pass
            if active_run:
                self._task_ro_data_version = data_ver
            else:
                self._task_last_idle_sig = idle_sig
            self._task_last_query_key = (ident, self.page, filter_mode)
            names = tuple(meta.get('die_names', ()))
            center_offset = self._package_center_offset(meta)
            source = path, self.page, names, filter_mode, center_offset
            previous = self.task_table_rows if source == self.task_table_source else ()
            if self.table.rowCount() != len(rows):
                self.table.setRowCount(len(rows))
            if [row[0] for row in rows] != [row[0] for row in previous]:
                self.table.setVerticalHeaderLabels([str(row[0]) for row in rows])
            role = getattr(QtCore.Qt,'ItemDataRole',QtCore.Qt).UserRole
            for i, row in enumerate(rows):
                if i < len(previous) and previous[i] == row:
                    continue
                _, package, coord, cell, preview, state, result, detail, lines, layer_pass = format_task_table_row(
                    row, meta, center_offset, full_dies=False,
                )
                for j, value in enumerate((package, coord, cell, preview, state, result)):
                    item = W.QTableWidgetItem(str(value)[:4000])
                    item.setToolTip(('\n'.join(lines) if j==3 else str(value))[:16000])
                    if j==3:item.setData(role, '\n'.join(lines))
                    if j==5 and detail:
                        item.setToolTip(detail[:16000]);item.setData(role,detail)
                    if j in (4,5) and layer_pass is not None:
                        item.setForeground(QtGui.QColor('#267347' if layer_pass else '#b1452c'))
                    self.table.setItem(i,j,item)
            self.task_table_source, self.task_table_rows = source, rows
            state = {'imported': '已导入', 'running': '运行中', 'paused': '已暂停', 'blocked': '需处理', 'completed': '已完成'}.get(meta.get('state'), meta.get('state', ''))
            groups = (meta.get('board_summary') or {}).get('quadrants', ())
            skipped = sum(g['skipped'] for g in groups) if groups else meta.get('skipped_packages', 0)
            warnings = meta.get('import_warning_count', 0)
            filter_tag = {'fail': f'筛选FAIL {count}/{total_count}', 'error': f'筛选ERROR {count}/{total_count}'}.get(filter_mode)
            count_text = filter_tag if filter_tag else f'共{total_count}封装'
            self.page_label.setText(f'{state} · 第{self.page + 1}/{max(1, (count + 199) // 200)}页 · {count_text}'
                                    + (f' · 跳过{skipped}封装' if skipped else '')
                                    + (f' · {warnings}条导入警告' if warnings else ''))
        except (OSError, ValueError, TypeError, sqlite3.Error):
            self._close_task_ro_conn()

    @staticmethod
    def die_text(pose, names=()):
        return format_die_pose(pose, names)

    def show_dies(self, row, column):
        if column not in (3,5) or not self.table.item(row,column):return
        role = getattr(QtCore.Qt,'ItemDataRole',QtCore.Qt).UserRole
        poses = self.table.item(row,column).data(role)
        if not poses:return
        dialog = W.QDialog(self); dialog.setWindowTitle('各DIE偏移设置' if column==3 else '补偿结果详情'); dialog.resize(780,520)
        layout = W.QVBoxLayout(dialog); text = W.QPlainTextEdit(); text.setReadOnly(True)
        text.setPlainText(poses)
        layout.addWidget(text)
        dialog.exec() if hasattr(dialog,'exec') else dialog.exec_()

    def eventFilter(self, obj, event):
        if obj is getattr(self, 'conversation_tab', None):
            kinds = getattr(QtCore.QEvent, 'Type', QtCore.QEvent)
            if event.type() == kinds.Show:
                self.conversation.set_display(True)
                self.conversation_timer.start()
            elif event.type() == kinds.Hide:
                self.conversation_timer.stop()
                self.conversation.set_display(False)
        return super().eventFilter(obj, event)

    def changeEvent(self, event):
        super().changeEvent(event)
        kinds = getattr(QtCore.QEvent, 'Type', QtCore.QEvent)
        if event.type() == kinds.WindowStateChange:
            timer = getattr(self, 'timer', None)
            conv_timer = getattr(self, 'conversation_timer', None)
            if self.isMinimized():
                if timer is not None:
                    timer.stop()
                if conv_timer is not None:
                    conv_timer.stop()
                self._close_task_ro_conn()
            elif not getattr(self, '_closed', False):
                if timer is not None and not timer.isActive():
                    timer.start()
                if conv_timer is not None and getattr(self, 'conversation_tab', None) is not None and self.conversation_tab.isVisible():
                    conv_timer.start()
                if hasattr(self, 'task_tab'):
                    self.refresh_visible_tasks()

    def hideEvent(self, event):
        self._close_task_ro_conn()
        super().hideEvent(event)

    def flush_conversation(self):
        if self.isMinimized():
            return
        lines = self.conversation.drain(80)
        if lines:self.conversation_view.appendPlainText('\n'.join(lines))

    def closeEvent(self, event):
        if getattr(self, '_closing_backends', False):
            event.ignore()
            return
        if self.worker:
            self.pending_close = True
            self.stop_work()
            event.ignore()
        else:
            self.pending_close = True
            self._closing_backends = True
            try:
                self.timer.stop()
                if getattr(self, '_wf_cancel_timer', None) is not None:
                    self._wf_cancel_timer.stop()
                    self._wf_cancel_timer = None
                self._close_task_ro_conn()
                self._live_map_active.clear()
                if getattr(self, 'live_map_window', None) is not None:
                    try:
                        self.live_map_window.close()
                        self.live_map_window.deleteLater()
                    except Exception:
                        pass
                    self.live_map_window = None
                if self.project_root is not None:
                    try:
                        self.persist(check_folder=False)
                    except (OSError, ValueError) as exc:
                        self.logger.error('关闭时项目设置未保存：%s', exc)
                try:
                    from .transport import has_linked_backends, linked_backend_names, shutdown_linked_backends
                    if has_linked_backends():
                        names = '、'.join(linked_backend_names(display=True)) or '联动后端'
                        msg = f'正在同步关闭联动后端进程（{names}）…'
                        self.progress.status(msg)
                        self.show_backend_spinner(msg, cancellable=False)
                        done_evt = threading.Event()
                        err_box = []
                        def _close_worker():
                            try:
                                shutdown_linked_backends(log=self.logger.info)
                            except Exception as exc:
                                err_box.append(exc)
                            finally:
                                done_evt.set()
                        closer = threading.Thread(target=_close_worker, name='rda-close-backends', daemon=True)
                        closer.start()
                        app = W.QApplication.instance()
                        flag = getattr(QtCore.QEventLoop, 'ProcessEventsFlag', QtCore.QEventLoop).ExcludeUserInputEvents
                        while not done_evt.is_set():
                            if app is not None:
                                app.processEvents(flag)
                            done_evt.wait(0.025)
                        closer.join(timeout=0.5)
                        self.hide_backend_spinner(force=True)
                        if err_box:
                            raise err_box[0]
                except Exception as exc:
                    self.hide_backend_spinner(force=True)
                    self.logger.warning('关闭联动后端进程时出现异常：%s', exc)
                self.conversation.close()
                try:
                    from die_shift_studio.worker_health import cleanup_registered_resources, cleanup_temp_artifacts
                    cleanup_registered_resources()
                    if getattr(self, '_wf_cancelled', False):
                        out_txt = self.output.text().strip()
                        private_dirs = [
                            (self.project_root / REALDATA_DIRECTORY / 'Output') if self.project_root else None,
                            (self.project_root / REALDATA_DIRECTORY / 'Cache') if self.project_root else None,
                        ]
                        scoped_targets = [
                            Path(out_txt) if out_txt else None,
                            self._wf_status_file,
                            self._wf_result_file,
                        ]
                        cleanup_temp_artifacts(private_dirs, target_files=scoped_targets)
                except Exception:
                    pass
                self._closed = True
                self.logger.info('GUI closed')
                event.accept()
            finally:
                self._closing_backends = False


def _match_backend_name(raw):
    return match_backend_name(raw)


def _is_foreign_default_endpoint(endpoint_text, backend):
    text = str(endpoint_text or '').strip()
    if not text:
        return False
    try:
        parent = Path(text).expanduser().resolve().parent
    except OSError:
        return False
    return any(default_endpoint(other).parent == parent for other in BACKENDS if other != backend)


def apply_startup_config(window, *, project=None, base_dir=None, layer_definition=None):
    """Apply CLI --project / --layer-definition or executable-adjacent startup JSON auto-open config."""
    root = base_dir if base_dir is not None else installation()
    from die_shift_studio.startup_config import (
        StartupConfig,
        load_env_automation_defaults,
        load_startup_config,
        resolve_startup_folder,
    )
    cfg = None
    from_env_cfg = False
    if base_dir is None:
        env_cfg = (os.environ.get('PLP_WF_STARTUP_CONFIG') or '').strip()
        if env_cfg and '\x00' not in env_cfg:
            try:
                env_cfg_path = Path(os.path.expandvars(env_cfg)).expanduser().resolve()
                if env_cfg_path.is_file():
                    cfg = load_startup_config('real_data', config_path=env_cfg_path)
                    from_env_cfg = True
            except (OSError, ValueError):
                cfg = None
    if cfg is None:
        if (
            base_dir is None
            and str(os.environ.get('DIE_SHIFT_WORKBENCH', '')).strip().lower() in ('1', 'true', 'yes', 'on')
            and not from_env_cfg
        ):
            # Workbench exports PLP_WF_STARTUP_CONFIG whenever it generates a startup JSON;
            # on a blank/CLI-only Workbench launch, ignore any stale leftover EXE-adjacent file.
            cfg = StartupConfig()
        else:
            cfg = load_startup_config('real_data', base_dir=root)

    env_defaults = load_env_automation_defaults()
    def _env_opt_path(*keys):
        for ek in keys:
            raw = (os.environ.get(ek) or '').strip()
            if raw and '\x00' not in raw:
                try:
                    return Path(os.path.expandvars(raw)).expanduser().resolve()
                except (OSError, ValueError):
                    return None
        return None
    eff_status_file = cfg.status_file or _env_opt_path('PLP_WF_STATUS_FILE')
    eff_result_file = cfg.result_file or _env_opt_path('PLP_WF_RESULT_FILE')
    eff_cancel_file = cfg.cancel_file or _env_opt_path('REALDATA_CANCEL_FILE', 'PLP_WF_CANCEL_FILE')
    eff_auto_close_err = (
        bool(cfg.auto_close_on_error)
        if cfg.config_path is not None
        else bool(env_defaults['auto_close_on_error'])
    )
    window.configure_workbench_hooks(
        status_file=eff_status_file,
        result_file=eff_result_file,
        cancel_file=eff_cancel_file,
        auto_close_on_error=eff_auto_close_err,
    )
    if getattr(cfg, 'no_global_queue', None) is not None and getattr(window, '_no_global_queue', None) is None:
        window._no_global_queue = cfg.no_global_queue

    def _startup_layer_def_matches(target_folder):
        if not cfg.layer_definition:
            return False
        if cfg.project is not None:
            return cfg.project.resolve() == target_folder.resolve()
        if cfg.raw_project:
            cfg_base = cfg.config_path.parent if cfg.config_path is not None else root
            raw_target = resolve_startup_folder(cfg.raw_project, base_dir=cfg_base, allow_cwd=False)
            return raw_target is not None and raw_target.resolve() == target_folder.resolve()
        return not cfg.explicit_disable

    cli_layer_def = None
    if isinstance(layer_definition, dict):
        cli_layer_def = layer_definition
    elif isinstance(layer_definition, (str, Path)) and str(layer_definition).strip():
        try:
            from .layer_def_common import load_layer_definition_file
            cli_layer_def = load_layer_definition_file(str(layer_definition).strip())
        except (OSError, ValueError) as exc:
            warn_ld = f'启动参数指定的图层定义文件无效，已忽略：{exc}'
            window.logger.warning('%s', warn_ld)
            window.log(warn_ld)

    def _collect_startup_compute_overrides(startup_cfg):
        out = {}
        for k in ('result_options', 'bypass_enabled', 'bypass_limits', 'skip_drc_enabled',
                  'skip_drc_limits', 'pose_bin_enabled', 'pose_bin_limits'):
            v = getattr(startup_cfg, k, None)
            if v is not None:
                out[k] = v
        return out

    startup_compute_overrides = _collect_startup_compute_overrides(cfg)

    if project:
        if cfg.backend_dirs:
            window.set_startup_backend_dirs(cfg.backend_dirs)
        window.apply_initial_tab(cfg.initial_tab)
        target = resolve_startup_folder(str(project), base_dir=root, allow_cwd=True)
        if target is None:
            msg = f'启动参数指定的项目文件夹不存在，已按默认状态启动：{project}'
            window.logger.warning('%s', msg)
            window.log(msg)
            window.progress.status(msg)
            if eff_auto_close_err:
                window._automation_failed = True
                window._wf_exit_code = 1
                window._wf_emit_status('failed', stage='config', message=msg, errors=[msg], force=True)
                window._wf_write_result(dict(state='error', message=msg, exit_code=1))
                QtCore.QTimer.singleShot(
                    0,
                    lambda: (not getattr(window, '_closed', False)) and window.close(),
                )
            return None
        if cli_layer_def is not None:
            cli_ld_src = layer_definition if isinstance(layer_definition, (str, Path)) else None
            window.set_startup_layer_definition(cli_layer_def, target, source_path=cli_ld_src)
        elif _startup_layer_def_matches(target):
            window.set_startup_layer_definition(cfg.layer_definition, target, source_path=cfg.layer_definition_path)
        if startup_compute_overrides and (
            (cfg.project is not None and cfg.project.resolve() == target.resolve())
            or (not cfg.raw_project and not cfg.explicit_disable)
        ):
            window.set_startup_compute_overrides(startup_compute_overrides, target)
        cli_auto = None
        if cfg.enabled:
            if (cfg.auto_create_task or cfg.auto_compute_panel or eff_auto_close_err
                    or cfg.workers is not None or cfg.memory_mb is not None):
                cli_auto = dict(
                    auto_create_task=bool(cfg.auto_create_task),
                    auto_compute_panel=bool(cfg.auto_compute_panel),
                    auto_close_on_finish=bool(cfg.auto_close_on_finish),
                    auto_close_on_error=eff_auto_close_err,
                    workers=cfg.workers,
                    memory_mb=cfg.memory_mb,
                )
        elif not cfg.explicit_disable:
            env_auto = load_env_automation_defaults()
            cli_workers = cfg.workers if (cfg.config_path is not None and not cfg.fatal_error) else env_auto['workers']
            cli_memory_mb = cfg.memory_mb if (cfg.config_path is not None and not cfg.fatal_error) else env_auto['memory_mb']
            if (env_auto['auto_create_task'] or env_auto['auto_compute_panel'] or eff_auto_close_err
                    or cli_workers is not None or cli_memory_mb is not None):
                cli_auto = dict(
                    env_auto,
                    auto_close_on_error=eff_auto_close_err,
                    workers=cli_workers,
                    memory_mb=cli_memory_mb,
                )
        QtCore.QTimer.singleShot(
            0,
            lambda p=str(target), auto=cli_auto: (not window.pending_close and not getattr(window, '_closed', False))
            and (window.open_folder(p, automation=auto) if auto is not None else window.open_folder(p)),
        )
        return None
    if cfg.warning:
        window.logger.warning('%s', cfg.warning)
        window.log(cfg.warning)
        window.progress.status(cfg.warning)
        if cfg.fatal_error and not cfg.enabled and not cfg.explicit_disable and eff_auto_close_err:
            window._automation_failed = True
            window._wf_exit_code = 1
            window._wf_emit_status('failed', stage='config', message=cfg.warning, errors=[cfg.warning], force=True)
            window._wf_write_result(dict(state='error', message=cfg.warning, exit_code=1))
            QtCore.QTimer.singleShot(0, lambda: (not getattr(window, '_closed', False)) and window.close())
            return cfg
    if cfg.backend_dirs:
        window.set_startup_backend_dirs(cfg.backend_dirs)
    if startup_compute_overrides:
        if cfg.project is not None:
            window.set_startup_compute_overrides(startup_compute_overrides, cfg.project)
        elif cfg.raw_project:
            cfg_base = cfg.config_path.parent if cfg.config_path is not None else root
            raw_target = resolve_startup_folder(cfg.raw_project, base_dir=cfg_base, allow_cwd=False)
            if raw_target is not None:
                window.set_startup_compute_overrides(startup_compute_overrides, raw_target)
        elif not cfg.explicit_disable:
            window.set_startup_compute_overrides(startup_compute_overrides, None)
    if cli_layer_def is not None:
        cli_ld_src = layer_definition if isinstance(layer_definition, (str, Path)) else None
        window.set_startup_layer_definition(cli_layer_def, cfg.project, source_path=cli_ld_src)
    elif cfg.layer_definition:
        if cfg.project is not None:
            window.set_startup_layer_definition(cfg.layer_definition, cfg.project, source_path=cfg.layer_definition_path)
        elif cfg.raw_project:
            cfg_base = cfg.config_path.parent if cfg.config_path is not None else root
            raw_target = resolve_startup_folder(cfg.raw_project, base_dir=cfg_base, allow_cwd=False)
            if raw_target is not None:
                window.set_startup_layer_definition(cfg.layer_definition, raw_target, source_path=cfg.layer_definition_path)
        else:
            window.set_startup_layer_definition(cfg.layer_definition, None, source_path=cfg.layer_definition_path)
    window.apply_initial_tab(cfg.initial_tab)
    if cfg.enabled and cfg.project is not None:
        if cfg.backend:
            matched = _match_backend_name(cfg.backend)
            if matched is not None:
                if window.current_backend() != matched:
                    # Apply session-local backend override without overwriting saved QSettings.
                    window.backend_combo.blockSignals(True)
                    window.backend_combo.setCurrentText(matched)
                    window.backend_combo.blockSignals(False)
                    window.endpoint.setText(str(default_endpoint(matched)))
                    window.connect_button.setStyleSheet('')
                    window.start_button.setStyleSheet('')
                    window._sync_create_cells_for_backend(matched)
                    window.update_backend_status()
                elif _is_foreign_default_endpoint(window.endpoint.text(), matched):
                    window.endpoint.setText(str(default_endpoint(matched)))
                    window.update_backend_status()
            else:
                warn = f'启动配置 {cfg.config_path.name} 中 backend={cfg.backend!r} 无效，继续使用当前后端。'
                window.logger.warning('%s', warn)
                window.log(warn)
        automation = None
        if (cfg.auto_create_task or cfg.auto_compute_panel or eff_auto_close_err
                or cfg.workers is not None or cfg.memory_mb is not None):
            automation = dict(
                auto_create_task=bool(cfg.auto_create_task),
                auto_compute_panel=bool(cfg.auto_compute_panel),
                auto_close_on_finish=bool(cfg.auto_close_on_finish),
                auto_close_on_error=eff_auto_close_err,
                workers=cfg.workers,
                memory_mb=cfg.memory_mb,
            )
        window.logger.info('Auto-opening project from %s: %s (link=%s, automation=%s)',
                           cfg.config_path, cfg.project, cfg.link, automation)
        window.log(f'已按启动配置 {cfg.config_path.name} 自动打开项目：{cfg.project}')
        QtCore.QTimer.singleShot(
            0,
            lambda p=str(cfg.project), lnk=cfg.link, auto=automation: (
                not window.pending_close and not getattr(window, '_closed', False)
            )
            and (window.open_folder(p, link=lnk, automation=auto) if auto is not None else window.open_folder(p, link=lnk)),
        )
    elif cfg.fatal_error and not cfg.enabled and not cfg.explicit_disable and cfg.raw_project and eff_auto_close_err:
        msg = cfg.warning or f'启动配置指定的项目无法使用：{cfg.raw_project}'
        window._automation_failed = True
        window._wf_exit_code = 1
        window._wf_emit_status('failed', stage='config', message=msg, errors=[msg], force=True)
        window._wf_write_result(dict(state='error', message=msg, exit_code=1))
        QtCore.QTimer.singleShot(
            0,
            lambda: (not getattr(window, '_closed', False)) and window.close(),
        )
    elif not cfg.explicit_disable and cfg.config_path is None:
        env_raw_proj = (os.environ.get('PLP_WF_JOB_DIR') or os.environ.get('PLP_WF_INPUT_DIR') or '').strip()
        if env_raw_proj:
            env_target = resolve_startup_folder(env_raw_proj, base_dir=root, allow_cwd=True)
            if env_target is not None:
                from die_shift_studio.startup_config import _has_real_data_project
                if _has_real_data_project(env_target):
                    env_auto = None
                    if (env_defaults['auto_create_task'] or env_defaults['auto_compute_panel'] or eff_auto_close_err
                            or env_defaults['workers'] is not None or env_defaults['memory_mb'] is not None):
                        env_auto = dict(env_defaults, auto_close_on_error=eff_auto_close_err)
                    QtCore.QTimer.singleShot(
                        0,
                        lambda p=str(env_target), auto=env_auto: (
                            not window.pending_close and not getattr(window, '_closed', False)
                        )
                        and (window.open_folder(p, automation=auto) if auto is not None else window.open_folder(p)),
                    )
    return cfg


def _apply_linux_cjk_font(app):
    """Select an installed CJK sans-serif fallback font on Linux without failing if absent."""
    if not sys.platform.startswith('linux'):
        return
    try:
        try:
            families = set(QtGui.QFontDatabase.families())
        except TypeError:
            families = set(QtGui.QFontDatabase().families())
        for name in ('Noto Sans CJK SC', 'Source Han Sans SC', 'WenQuanYi Micro Hei', 'WenQuanYi Zen Hei', 'DejaVu Sans'):
            if name in families:
                font = QtGui.QFont(app.font())
                font.setFamily(name)
                app.setFont(font)
                return
    except Exception:
        pass


def _install_posix_signal_bridge(window):
    """Bridge POSIX SIGTERM/SIGINT safely into Qt's main loop via a polling QTimer."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    pending = []
    prev = {}

    def _handler(signum, _frame):
        sig_name = signal.Signals(signum).name if hasattr(signal, 'Signals') else str(signum)
        pending.append(sig_name)

    for sname in ('SIGTERM', 'SIGINT'):
        sig = getattr(signal, sname, None)
        if sig is None:
            continue
        try:
            prev[sig] = signal.getsignal(sig)
            signal.signal(sig, _handler)
        except (OSError, ValueError):
            pass

    timer = QtCore.QTimer(window)
    timer.setInterval(150)

    def _check():
        if pending and not getattr(window, '_closed', False):
            sig_name = pending.pop(0)
            window._handle_termination_signal(sig_name)

    timer.timeout.connect(_check)
    timer.start()

    def _cleanup():
        try:
            timer.stop()
        except Exception:
            pass
        for sig, old in prev.items():
            try:
                signal.signal(sig, old)
            except (OSError, ValueError):
                pass

    return _cleanup


def launch(project=None, *, layer_definition=None, no_global_queue=None):
    for _stream_name in ('stdout', 'stderr'):
        _s = getattr(sys, _stream_name, None)
        if _s is not None and hasattr(_s, 'reconfigure'):
            try:
                _s.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
            except Exception:
                pass
    app = W.QApplication.instance() or W.QApplication([])
    app.setApplicationName('RealDataAnalyse')
    _apply_linux_cjk_font(app)
    from die_shift_studio.app_icon import window_icon
    app.setWindowIcon(window_icon(green=True))
    window = Window(no_global_queue=no_global_queue)
    cleanup_signals = _install_posix_signal_bridge(window)
    try:
        window.show()
        apply_startup_config(window, project=project, layer_definition=layer_definition)
        code = app.exec() if hasattr(app, 'exec') else app.exec_()
    finally:
        cleanup_signals()
    try:
        wf_code = int(getattr(window, '_wf_exit_code', 0) or 0)
        auto_failed = bool(getattr(window, '_automation_failed', False))
    except RuntimeError:
        wf_code = 0
        auto_failed = False
    if wf_code:
        return wf_code
    return 1 if auto_failed else code
