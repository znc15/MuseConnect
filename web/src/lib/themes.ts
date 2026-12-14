export const palettes = [
  { id: "teal-sage", name: "青苔翠", neutral: "sage", accent: "teal" },
  { id: "indigo-slate", name: "靛蓝深空", neutral: "slate", accent: "indigo" },
  { id: "iris-mauve", name: "极光紫鸢", neutral: "mauve", accent: "iris" },
  { id: "amber-sand", name: "暖砂琥珀", neutral: "sand", accent: "amber" },
  { id: "graphite", name: "石墨极简", neutral: "gray", accent: "slate" },
  { id: "crimson-mauve", name: "绯霞玫瑰", neutral: "mauve", accent: "crimson" },
] as const;

export type Palette = typeof palettes[number]["id"];
export const defaultPalette = palettes[0].id;
