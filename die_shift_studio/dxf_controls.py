"""Collapsible export preferences; no control mutates numerical/visible geometry."""
from dataclasses import asdict
from .qt_compat import QtWidgets as W,Qt
from .dxf_settings import DxfSettings

def build(window,layout):
    header,body,form=window.collapsible(layout,'DXF输出参数',window.setting_sections)
    hint=W.QLabel('动静区输出：_A_1/_A_2… 按跟随芯片编号拆分运动侧、_B 固定侧、_C 动区，同一图形按层成块。PKG_REF 为封装边框，DIE1/DIE2… 为各芯片边框。按层叠表的导出勾选和输出比例写入。');hint.setWordWrap(True);form.addRow(hint)
    fields={};window.dxf_fields=fields
    box=W.QComboBox()
    box.addItem('闭合轮廓；含孔图形保留HATCH','outline')
    box.addItem('全部使用HATCH面','hatch')
    fields['polygon_mode']=box;form.addRow('DXF实体',box)
    for key,title in (('merge_layers','Merge 导出层图案'),('separate_holes','孔洞单独输出到 _holes 图层'),('show_fill','显示 HATCH 填充'),('region_auto_join','动静区自动JOIN'),('straighten_vertices','修复接近180°的折线'),('circle_arcs','整圆导出为圆弧')):
        box=W.QCheckBox(title);fields[key]=box;form.addRow(box)
    angle=W.QDoubleSpinBox();angle.setDecimals(2);angle.setRange(0.,45.);angle.setSingleStep(.1);angle.setSuffix(' °');angle.setKeyboardTracking(False)
    fields['straighten_tolerance_deg']=angle;form.addRow('折线合并阈值',angle)
    fields['merge_layers'].setToolTip('默认开启：在独立导出副本内逐层合并相接、重叠和重复图形。关闭仍输出已展开的顶层几何，不恢复层级。')
    fields['separate_holes'].setToolTip('主图层写外轮廓，孔洞写同名_holes层；目标CAD须将孔洞层作为减法掩膜，不能直接视为同层实心铜。')
    fields['show_fill'].setToolTip('只改变DXF的FILLMODE显示偏好；仍保留HATCH实体与孔洞。')
    fields['region_auto_join'].setToolTip('默认开启。勾选后，动静区DXF中每个块内首尾相接的线段将自动合并为一条长多段线，闭合环以闭合多段线输出。')
    fields['straighten_vertices'].setToolTip('默认开启。把夹角在180°±阈值以内的相邻边合并成一条直线，消除GDS把直线AC拆成AB+BC造成的多余折点；只删除近共线的中间点，铜皮形状变化不超过阈值。')
    fields['circle_arcs'].setToolTip('默认开启。KLayout没有圆弧，整圆通常存成正n边形多段线；勾选后，符合整圈圆周采样条件的图形将输出为CIRCLE实体（HATCH模式下用两段180°圆弧作边界）。只对360°整圆生效，局部圆弧、椭圆和带缺口的圆仍按多段线输出。')
    angle.setToolTip('默认1°。例如1°表示夹角在179°—180°之间的折点会被合并为直线；设为0等效于不修复，最大45°。')
    scale=W.QDoubleSpinBox();scale.setDecimals(6);scale.setRange(1e-6,1e6);scale.setKeyboardTracking(False)
    fields['scale']=scale;form.addRow('输出比例',scale)
    scale.setToolTip('以顶层原点等比例缩放最终输出坐标，默认1；文件长度单位仍为μm，不修改工程图形。')
    def changed(*_):
        values={k:w.currentData() if isinstance(w,W.QComboBox) else w.isChecked() if isinstance(w,W.QCheckBox) else w.value() for k,w in fields.items()}
        window.dxf_settings=DxfSettings.from_dict(values)
    for widget in fields.values():
        (widget.currentIndexChanged if isinstance(widget,W.QComboBox) else widget.toggled if isinstance(widget,W.QCheckBox) else widget.valueChanged).connect(changed)
    fields['straighten_vertices'].toggled.connect(angle.setEnabled)
    restore(window)

def restore(window):
    for key,value in asdict(window.dxf_settings).items():
        widget=window.dxf_fields.get(key)
        if widget is None:continue
        widget.blockSignals(True)
        if isinstance(widget,W.QComboBox):widget.setCurrentIndex(widget.findData(value))
        elif isinstance(widget,W.QCheckBox):widget.setChecked(value)
        else:widget.setValue(value)
        widget.blockSignals(False)
    if 'straighten_vertices' in window.dxf_fields:
        window.dxf_fields['straighten_tolerance_deg'].setEnabled(window.dxf_fields['straighten_vertices'].isChecked())
