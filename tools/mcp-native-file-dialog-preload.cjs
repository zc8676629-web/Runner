/** 日常Chrome的MCP兼容层：保留系统选文件窗口，限制标签附带信息读取时长。
 * 官方包不落盘修改；启动时校验唯一代码锚点，版本漂移则在连接浏览器前明确失败。
 * 自动化上传继续通过Runner原生setInputFiles，不常驻拦截人的文件选择器。
 */
'use strict';
const Module = require('node:module');

const chooserRegistration = `eventsHelper.addEventListener(p, "filechooser", (chooser) => {
            this.setModalState({
              type: "fileChooser",
              description: "File chooser",
              fileChooser: chooser,
              clearedBy: { tool: uploadFile.schema.name, skill: "upload" }
            });
          })`;

/** 仅跳过CDP既有浏览器的MCP常驻监听，独立托管浏览器保留官方行为。 */
function preserveNativeFileDialogs(source) {
  const pieces = source.split(chooserRegistration);
  if (pieces.length !== 2) throw Error('MCP_NATIVE_FILE_DIALOG_ANCHOR_CHANGED');
  return pieces.join(`...(context.config.browser.cdpEndpoint ? [] : [${chooserRegistration}])`);
}

const headerReads = `          await this._raceAgainstModalStates(async () => {
            title = await this.page.title();
          });
          consoleCounts = await this.consoleMessageCount();`;

/** 标签摘要不是业务断言；无执行上下文的闲置页不能拖住所有工具响应。 */
async function readHeaderMetadata(read, fallback, timeoutMs = 1000) {
  let timer;
  try {
    return await Promise.race([
      Promise.resolve().then(read).catch(() => fallback),
      new Promise((resolve) => {
        timer = setTimeout(() => resolve(fallback), timeoutMs);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

/** 只限制 CDP 的附带摘要读取；正文、操作和业务断言仍保留原始错误。 */
function boundHeaderMetadata(source) {
  const pieces = source.split(headerReads);
  if (pieces.length !== 2) throw Error('MCP_HEADER_METADATA_ANCHOR_CHANGED');
  const helper = readHeaderMetadata.toString();
  return pieces.join(`          if (this.context.config.browser.cdpEndpoint) {
            [title, consoleCounts] = await Promise.all([
              (${helper})(() => this.page.title(), "[metadata unavailable]"),
              (${helper})(() => this.consoleMessageCount(), {
                total: 0, errors: 0, warnings: 0, unavailable: true
              })
            ]);
          } else {
${headerReads}
          }`);
}

/** 在官方单文件bundle载入时适配，不增加连接、标签或后台轮询。 */
function install() {
  const compile = Module.prototype._compile;
  Module.prototype._compile = function (source, filename) {
    if (/[\\/]playwright-core[\\/]lib[\\/]coreBundle\.js$/.test(filename)) {
      source = preserveNativeFileDialogs(source);
      source = boundHeaderMetadata(source);
    }
    return compile.call(this, source, filename);
  };
}

module.exports = {
  chooserRegistration,
  preserveNativeFileDialogs,
  headerReads,
  readHeaderMetadata,
  boundHeaderMetadata,
};
if (process.env.RUNNER_MCP_NATIVE_FILE_DIALOGS === '1') install();
