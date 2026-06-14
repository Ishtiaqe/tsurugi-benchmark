/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        bg:        '#0d1117',
        surface:   '#161b22',
        surface2:  '#21262d',
        border:    '#30363d',
        primary:   '#58a6ff',
        success:   '#3fb950',
        error:     '#f85149',
        warning:   '#d29922',
        text:      '#c9d1d9',
        muted:     '#8b949e',
        faint:     '#484f58',
      },
      fontFamily: {
        mono: ['JetBrains Mono', 'Fira Code', 'Consolas', 'monospace'],
      },
    },
  },
  plugins: [],
}
