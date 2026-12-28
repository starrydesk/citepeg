/**
 * 中文学术姓氏拼音映射（内置常见姓氏、复姓与多音字姓氏标准读音，支持外部手动覆写）：
 * 重点覆盖 PoC #3b 锁定的多音字姓氏：单 -> Shan, 仇 -> Chou, 解 -> Xie, 曾 -> Zeng, 查 -> Zha, 区 -> Ou, 朴 -> Piao 等。
 */

export const COMPOUND_SURNAMES = [
  '欧阳',
  '司马',
  '上官',
  '诸葛',
  '司徒',
  '皇甫',
  '慕容',
  '长孙',
  '宇文',
  '令狐',
]

const SURNAME_PINYIN_MAP: Record<string, string> = {
  // 多音字姓氏权威读音
  单: 'Shan',
  仇: 'Chou',
  解: 'Xie',
  曾: 'Zeng',
  查: 'Zha',
  区: 'Ou',
  朴: 'Piao',
  盖: 'Ge',
  纪: 'Ji',
  任: 'Ren',
  华: 'Hua',
  燕: 'Yan',
  乐: 'Yue',
  翟: 'Zhai',
  覃: 'Qin',
  种: 'Chong',
  尉: 'Yu',
  // 复姓
  欧阳: 'Ouyang',
  司马: 'Sima',
  上官: 'Shangguan',
  诸葛: 'Zhuge',
  司徒: 'Situ',
  皇甫: 'Huangfu',
  慕容: 'Murong',
  // 高频汉姓与常见名字字表
  安: 'An',
  白: 'Bai',
  毕: 'Bi',
  蔡: 'Cai',
  曹: 'Cao',
  常: 'Chang',
  陈: 'Chen',
  程: 'Cheng',
  崔: 'Cui',
  戴: 'Dai',
  邓: 'Deng',
  丁: 'Ding',
  董: 'Dong',
  杜: 'Du',
  段: 'Duan',
  范: 'Fan',
  方: 'Fang',
  冯: 'Feng',
  傅: 'Fu',
  高: 'Gao',
  葛: 'Ge',
  龚: 'Gong',
  顾: 'Gu',
  郭: 'Guo',
  韩: 'Han',
  何: 'He',
  贺: 'He',
  侯: 'Hou',
  胡: 'Hu',
  黄: 'Huang',
  贾: 'Jia',
  江: 'Jiang',
  姜: 'Jiang',
  蒋: 'Jiang',
  金: 'Jin',
  孔: 'Kong',
  赖: 'Lai',
  雷: 'Lei',
  黎: 'Li',
  李: 'Li',
  梁: 'Liang',
  廖: 'Liao',
  林: 'Lin',
  刘: 'Liu',
  龙: 'Long',
  卢: 'Lu',
  陆: 'Lu',
  罗: 'Luo',
  吕: 'Lv',
  马: 'Ma',
  毛: 'Mao',
  孟: 'Meng',
  莫: 'Mo',
  潘: 'Pan',
  彭: 'Peng',
  钱: 'Qian',
  秦: 'Qin',
  邱: 'Qiu',
  邵: 'Shao',
  沈: 'Shen',
  施: 'Shi',
  石: 'Shi',
  史: 'Shi',
  宋: 'Song',
  苏: 'Su',
  孙: 'Sun',
  谭: 'Tan',
  汤: 'Tang',
  唐: 'Tang',
  陶: 'Tao',
  田: 'Tian',
  万: 'Wan',
  汪: 'Wang',
  王: 'Wang',
  韦: 'Wei',
  魏: 'Wei',
  文: 'Wen',
  吴: 'Wu',
  武: 'Wu',
  夏: 'Xia',
  肖: 'Xiao',
  萧: 'Xiao',
  谢: 'Xie',
  熊: 'Xiong',
  徐: 'Xu',
  许: 'Xu',
  薛: 'Xue',
  严: 'Yan',
  阎: 'Yan',
  杨: 'Yang',
  姚: 'Yao',
  叶: 'Ye',
  易: 'Yi',
  殷: 'Yin',
  尹: 'Yin',
  于: 'Yu',
  余: 'Yu',
  袁: 'Yuan',
  张: 'Zhang',
  章: 'Zhang',
  赵: 'Zhao',
  郑: 'Zheng',
  钟: 'Zhong',
  周: 'Zhou',
  朱: 'Zhu',
  邹: 'Zou',
  // 常见名
  一: 'Yi',
  二: 'Er',
  三: 'San',
  四: 'Si',
  五: 'Wu',
  六: 'Liu',
  七: 'Qi',
  八: 'Ba',
  九: 'Jiu',
  明: 'Ming',
  洋: 'Yang',
  伟: 'Wei',
  芳: 'Fang',
  敏: 'Min',
  静: 'Jing',
  修: 'Xiu',
  蔚: 'Wei',
}

const CJK_RE = /[\u4e00-\u9fff]/

export function containsChinese(text: string): boolean {
  return CJK_RE.test(text)
}

export function splitChineseFullName(fullName: string): { family: string; given: string } {
  const trimmed = fullName.trim()
  for (const comp of COMPOUND_SURNAMES) {
    if (trimmed.startsWith(comp) && trimmed.length > comp.length) {
      return { family: comp, given: trimmed.slice(comp.length) }
    }
  }
  if (trimmed.length >= 2) {
    return { family: trimmed.slice(0, 1), given: trimmed.slice(1) }
  }
  return { family: trimmed, given: '' }
}

export function inferPinyinToken(zhText: string): string {
  if (!zhText) return ''
  if (SURNAME_PINYIN_MAP[zhText]) return SURNAME_PINYIN_MAP[zhText]
  let out = ''
  for (const ch of zhText) {
    out += SURNAME_PINYIN_MAP[ch] ?? ch
  }
  return out
}
