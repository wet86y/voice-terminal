/** 测试模块解析：沿用已有断言，将旧包导入指向本次工作区源码。 */
import { register } from 'node:module'

register(new URL('./source-loader.mjs', import.meta.url))
const { register: registerTypeScript } = await import(new URL(
  '../../../../.local/build/dsh/source/node_modules/tsx/dist/esm/api/index.mjs', import.meta.url))
// 项目源码直接执行；宿主及第三方依赖复用现有安装，不重新编译宿主依赖图。
registerTypeScript({ tsconfig: false })
