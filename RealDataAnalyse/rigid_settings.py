"""Project-owned layer mappings and manufacturing enclosure requirements."""
import json
import os
from pathlib import Path
from die_shift_studio.qt_compat import QtWidgets as W, run_dialog, ACCEPTED
from .rigid_backend import config_path,load_config
from .re_project_format import is_project as is_re_project,manufacturing_settings,update_manufacturing


def edit_settings(parent,project):
    path=config_path(project)
    try:
        settings=json.loads(path.read_bytes()) if path.exists() else dict(
            schema=1,source='',package_layer=[5,0],die_layer=[6,0],v0_layer=[3,0],
            rdl_layers={'RDL1':[1,0],'UBM':[2,0]},via_layers={'V1:2':[4,0]},
            disabled_bodies=[],default_min_um=15,minima_um={},edge_min_um=30,
            main_priority=2,input_angle_direction='ccw',fail_layer=[900,0])
        project_data=settings if is_re_project(settings) else None
        if project_data:settings=manufacturing_settings(project_data)
    except (OSError,ValueError) as exc:
        W.QMessageBox.warning(parent,'设置读取失败',f'无法载入刚体设置，当前设置未更新。请检查文件路径与格式。\n{exc}');return False
    dialog=W.QDialog(parent);dialog.setWindowTitle('分层补偿设置');dialog.resize(710,740)
    layout=W.QVBoxLayout(dialog);form=W.QFormLayout();layout.addLayout(form)
    source=W.QLineEdit(settings['source']);source_row=W.QHBoxLayout();source_row.addWidget(source)
    browse=W.QPushButton('选择完整 GDS');source_row.addWidget(browse);form.addRow('完整分层图纸',source_row)
    def choose():
        value,_=W.QFileDialog.getOpenFileName(dialog,'选择包含全部 RDL / UBM 的图纸',str(Path(project).parent),'GDS (*.gds)')
        if value:source.setText(os.path.relpath(value,Path(project).parent))
    browse.clicked.connect(choose)
    fields={}
    for title,key in [('封装边框','package_layer'),('DIE 边框','die_layer'),('DIE 过孔 V0:1','v0_layer'),('FAIL 标记（空闲层）','fail_layer')]:
        fields[key]=W.QLineEdit('/'.join(map(str,settings.get(key,[900,0]))));form.addRow(title,fields[key])
    def number(title,key,default,minimum=0):
        field=W.QDoubleSpinBox();field.setRange(minimum,1e6);field.setDecimals(3);field.setValue(settings.get(key,default));form.addRow(title,field);fields[key]=field
    number('默认最小 overlap（μm）','default_min_um',15)
    number('RDL 最小边距（μm）','edge_min_um',30)
    number('主 DIE 优先系数（按较大面积识别）','main_priority',2,.001)
    angle=W.QComboBox();angle.addItem('正角度为逆时针（原 RealDataAnalyse 约定）','ccw');angle.addItem('正角度为顺时针（RE_demo 约定）','cw')
    angle.setCurrentIndex(0 if settings.get('input_angle_direction','ccw')=='ccw' else 1);form.addRow('测量数据角度方向',angle)
    layout.addWidget(W.QLabel('同一物理层整体补偿；UBM 固定。主 DIE 按面积自动识别。层号填写 layer/datatype。'))
    table=W.QTableWidget(0,3);table.setHorizontalHeaderLabels(['层名（RDL1、V1:2、…、UBM）','GDS 层号','禁用补偿'])
    table.horizontalHeader().setStretchLastSection(True);table.setColumnWidth(0,300);table.setColumnWidth(1,140);layout.addWidget(table)
    def add_row(name='',value=''):
        row=table.rowCount();table.insertRow(row)
        table.setItem(row,0,W.QTableWidgetItem(name));table.setItem(row,1,W.QTableWidgetItem(value))
        check=W.QCheckBox();check.setChecked(name in settings.get('disabled_bodies',[]) or name=='UBM')
        if name=='UBM':check.setEnabled(False);check.setToolTip('UBM 为固定端，不参与补偿')
        table.setCellWidget(row,2,check)
    for name,key in [*settings['rdl_layers'].items(),*settings['via_layers'].items()]:add_row(name,'/'.join(map(str,key)))
    row_buttons=W.QHBoxLayout();add=W.QPushButton('增加层');remove=W.QPushButton('移除选中层')
    add.clicked.connect(lambda:add_row());remove.clicked.connect(lambda:table.removeRow(table.currentRow()))
    row_buttons.addWidget(add);row_buttons.addWidget(remove);layout.addLayout(row_buttons)
    layout.addWidget(W.QLabel('特定孔口最小 overlap（留空则使用默认值）；V0:1_down 随 DIE 刚体运动，无需校核。'))
    minima=W.QPlainTextEdit();minima.setMaximumHeight(110)
    minima.setPlaceholderText('主DIE_V0:1_up = 15\n副DIE_V0:1_up = 15\nV1:2_down = 15\nV1:2_up = 15')
    minima.setPlainText('\n'.join(f'{k} = {v}' for k,v in settings.get('minima_um',{}).items()));layout.addWidget(minima)
    notice=W.QLabel('按当前实测姿态搜索；步长 0.05 μm / 0.05°，合格容差 0.01 μm。\n未找到达标方案的封装不输出制造铜皮，输出 FAIL 标记及原因。');notice.setWordWrap(True);layout.addWidget(notice)
    actions=getattr(W.QDialogButtonBox,'StandardButton',W.QDialogButtonBox)
    buttons=W.QDialogButtonBox(actions.Save|actions.Cancel);layout.addWidget(buttons)
    buttons.button(actions.Save).setText('保存')
    buttons.button(actions.Cancel).setText('取消')
    def parse_layer(text):
        values=[int(v) for v in text.strip().split('/')]
        if len(values)!=2 or any(not 0<=v<=65535 for v in values):raise ValueError('层号须为 layer/datatype，例如 1/0')
        return values
    def save():
        try:
            result=dict(settings,source=source.text().strip(),rdl_layers={},via_layers={},disabled_bodies=[],minima_um={})
            result.pop('top_cell',None) if result['source']!=settings['source'] else None
            for key in ('package_layer','die_layer','v0_layer','fail_layer'):result[key]=parse_layer(fields[key].text())
            for key in ('default_min_um','edge_min_um','main_priority'):result[key]=fields[key].value()
            result['input_angle_direction']=angle.currentData()
            names=set()
            for row in range(table.rowCount()):
                name=table.item(row,0).text().strip();key=parse_layer(table.item(row,1).text())
                if name in names:raise ValueError('层名不能重复')
                names.add(name)
                if name=='UBM' or name.startswith('RDL'):result['rdl_layers'][name]=key
                elif name.startswith('V'):result['via_layers'][name]=key
                else:raise ValueError('层名须为 RDL1、V1:2 等，或 UBM')
                if name!='UBM' and table.cellWidget(row,2).isChecked():result['disabled_bodies'].append(name)
            for line in minima.toPlainText().splitlines():
                if line.strip():
                    name,value=line.split('=',1);result['minima_um'][name.strip()]=float(value)
            load_config(project,result)  # Validate geometry ownership and all physical-layer mappings.
            from die_shift_studio.jobs import atomic_save
            if project_data:
                import shutil
                from .storage import sha256
                source_path=Path(result['source']);source_path=(path.parent/source_path).resolve() if not source_path.is_absolute() else source_path.resolve()
                if not source_path.is_relative_to(path.parent):
                    target=path.parent/source_path.name
                    if target.exists() and sha256(target)!=sha256(source_path):target=path.parent/(source_path.stem+'_'+sha256(source_path)[:10]+source_path.suffix)
                    if not target.exists():shutil.copy2(source_path,target)
                    source_path=target
                result['source']=source_path.relative_to(path.parent).as_posix()
                if json.loads(path.read_bytes())!=project_data:
                    raise ValueError('工程已被其他窗口修改，请重新打开工程后再保存')
                saved=update_manufacturing(project_data,result);saved['sha256']=sha256(source_path)
                atomic_save(path,saved)
            else:
                path.parent.mkdir(parents=True,exist_ok=True);atomic_save(path,result)
            dialog.accept()
        except (OSError,ValueError,KeyError,AttributeError) as exc:W.QMessageBox.warning(dialog,'设置未保存',f'刚体设置写入失败，本次修改未保存。请检查参数及目录权限。\n{exc}')
    buttons.accepted.connect(save);buttons.rejected.connect(dialog.reject)
    return run_dialog(dialog)==ACCEPTED
