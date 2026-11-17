/** Tailwind 配置：必须关闭 preflight，避免覆盖 MUI 的全局基线样式。 */
module.exports = {
  content: ['./index.html', './src/**/*.{js,jsx,ts,tsx}'],
  corePlugins: {
    preflight: false,
  },
  theme: {
    extend: {
      colors: {
        brand: '#4f97d4',
      },
    },
  },
  plugins: [],
};
