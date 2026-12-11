# RE 分层补偿项目

`RealDataAnalyze_RUN.bat` 的 `LayerCompensation` 后端现可直接选择 `D:/Deepseek/RE_new/RE_gds_analysis/Jobs/SH22` 等项目文件夹。文件夹包含唯一的 `*.re_gds.json`，不需要额外伪造 `.dshift.json`。

工程物理参数直接读取 `.re_gds.json` 的 `config`：层号、各孔口min、RDL边距、禁用层、主副DIE及初始补偿。制造端的「分层补偿设置」保存会写回同一份项目存档；在分析工具中重新打开即可看到修改。不另建第二份 `LayerCompensation.json`。原有旧工程继续使用其已有 `LayerCompensation.json`，不受影响。

测量、任务及输出仍在项目 `RealDataAnalyse/Excel、Tasks、Output、Cache、logs` 下。SH22的原始测量位于 `Excel/101` 和 `102`，原单位mm、正角逆时针，导入后400个封装配对完整。Excel根目录另外两份以 `no,x1,y1,angle1,x2,y2,angle2` 为列的XLSX供分析工具使用，已转换为μm及顺时针正角，不属于原机台CSV格式。

在分析工具新建项目后，应点击「保存项目」再在制造端打开。普通制造任务在运行时读取当前存档，并记录参数快照。修改项目参数后重新出图，不会更改已经生成的历史图纸。两个窗口同时编辑时，应保存后在另一窗口重新打开；分析工具会阻止旧窗口覆盖已被修改的存档。

新项目各文件采用相对路径，迁移时复制整个项目文件夹。旧历史制造任务数据库不应直接当作新工程可继续运行的任务；应以项目内保留的原始测量文件创建新任务。
