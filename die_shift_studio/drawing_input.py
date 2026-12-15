"""General DXF drawing import using KLayout's native DXF reader."""
from pathlib import Path
from tempfile import mkdtemp
import shutil

from .qt_compat import QtWidgets as W, run_dialog, ACCEPTED

UNITS = {1:25400.,2:304800.,4:1000.,5:10000.,6:1e6,8:.0254,9:25.4,
         10:914400.,13:1.,14:1e5,15:1e7,16:1e9,21:1200e6/3937}


def options_dialog(window,path):
    from ezdxf.lldxf.validator import dxf_info
    from ezdxf.lldxf.const import DXFError
    try:
        with open(path,encoding='latin1',errors='replace') as stream:
            scale=UNITS.get(dxf_info(stream).insert_units,1.)
    except (OSError,ValueError,AttributeError,DXFError):
        scale=1.
    dialog=W.QDialog(window);dialog.setWindowTitle('DXF 导入参数 · KLayout')
    form=W.QFormLayout(dialog)
    fields={}
    def number(key,label,lo,hi,value,digits):
        field=W.QSpinBox() if digits==0 else W.QDoubleSpinBox()
        if digits:field.setDecimals(digits)
        field.setRange(lo,hi);field.setValue(value);fields[key]=field.value;form.addRow(label,field)
    def flag(key,label,value):
        field=W.QCheckBox(label);field.setChecked(value);fields[key]=field.isChecked;form.addRow(field)
    number('unit','每 DXF 单位对应 / μm',.000000001,1e12,scale,9)
    number('dbu','数据库网格 / μm',.000000001,1000,.001,9)
    mode=W.QComboBox();mode.addItems(['自动','保留线','零宽闭合多段线转面','合并零宽线为面','合并并闭合开口轮廓'])
    fields['polyline_mode']=mode.currentIndex;form.addRow('多段线处理',mode)
    number('circle_points','整圆插值点数',4,16384,100,0)
    number('circle_accuracy','圆弧近似精度 / μm',0.,1e6,0.,6)
    number('contour_accuracy','轮廓闭合容差 / μm',0.,1e6,0.,6)
    flag('keep_layer_names','保留 DXF 图层名称',True)
    flag('keep_other_cells','保留未被顶层引用的 Cell',False)
    flag('render_texts_as_polygons','文字转换为多边形',False)
    number('text_scaling','文字比例 / %',.01,10000,100,2)
    buttons=W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok|W.QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept);buttons.rejected.connect(dialog.reject);form.addRow(buttons)
    if run_dialog(dialog)!=ACCEPTED:return None
    return {k:read() for k,read in fields.items()}


def open_dxf(window,path):
    if window.native_tools.available is False:
        window.error('DXF 导入需要 KLayout。请在“设置 → 通用”配置安装位置。');return
    options=options_dialog(window,path)
    if options is None:return
    source=Path(path).resolve()
    def convert(progress):
        from .native_backend import backend
        from .resources import cancel_check
        folder=Path(mkdtemp(prefix='dsa-dxf-'))
        output=folder/(source.stem+'.oas')
        try:
            progress(10,'KLayout 正在将 DXF 转换为 OAS')
            request=dict(op='dxf_to_oas',path=str(source),output=str(output),options=options)
            recovered=False
            try:
                names=backend().execute(request)
            except RuntimeError as original:
                # A native parse error may be repairable as DXF structure.
                # Retry from a temporary copy and never rewrite the user's drawing.
                from ezdxf import recover
                from ezdxf.lldxf.const import DXFError
                try:
                    drawing,audit=recover.readfile(source)
                    if audit.has_errors:raise original
                    repaired=folder/'recovered.dxf'
                    drawing.saveas(repaired)
                    names=backend().execute(dict(request,path=str(repaired)))
                    recovered=True
                except (DXFError,OSError,ValueError):
                    raise original from None
            cancel_check()
            return output,names,recovered
        except BaseException:
            shutil.rmtree(folder,ignore_errors=True);raise
    def opened(result):
        output,names,recovered=result
        if window._closing:
            shutil.rmtree(output.parent,ignore_errors=True);return
        if window.worker is not None:
            from .qt_compat import QtCore
            QtCore.QTimer.singleShot(20,lambda:opened(result));return
        window._drawing_temp_dirs.append(output.parent)
        if recovered:window.log_bus.emit('已从临时修复副本读取 DXF。','WARNING')
        from .layer_roles import ROLES
        from .recognition import TAGS
        outline={'PKG_REF':'封装边框','RKG_REF':'封装边框','DIE_REF':'芯片边框'}
        roles={k:(name if name in ROLES else outline.get(name.upper(),TAGS.get(name.upper(),'不参与'))) for k,name in names.items() if name}
        metadata=dict(dxf_source=str(source),dxf_layer_names=names,drawing_import_options=options)
        window.load_gds(output,source_metadata=metadata,layer_role_hints={k:v for k,v in roles.items() if v!='不参与'})
    # A worker delivers success before releasing the main worker slot.
    from .qt_compat import QtCore
    window.start_worker(convert,lambda result:QtCore.QTimer.singleShot(0,lambda:opened(result)),operation='DXF 转换')
