import { useEffect, useRef, useState } from 'react'
import {
  ComposedChart,
  Bar,
  Line,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  Legend,
  ResponsiveContainer,
  ReferenceLine
} from 'recharts'
import './WeatherChart.css'
import { latestOnly } from '../api'
import { chartRows, weatherStats, tempDomain, formatDegrees } from '../weather'

function WeatherChart({ timeRange, onTimeRangeChange }) {
  const [weatherHistory, setWeatherHistory] = useState([])
  const [stats, setStats] = useState(null)
  const [loading, setLoading] = useState(true)
  const fetchLatest = useRef(latestOnly()).current

  useEffect(() => {
    fetchWeatherHistory(timeRange)
    const interval = setInterval(() => fetchWeatherHistory(timeRange), 15 * 60 * 1000) // Refresh every 15 min
    return () => clearInterval(interval)
  }, [timeRange])

  const fetchWeatherHistory = async (chartHours) => {
    // The 24h, 3d and 7d stats sum a week of hours, whatever range the chart shows
    const hours = Math.max(chartHours, 168)
    try {
      await fetchLatest(`/weather/history?hours=${hours}`, data => {
        const now = Date.now()
        setWeatherHistory(chartRows(data, chartHours, now))
        setStats(weatherStats(data, now))
      })
    } catch (err) {
      // Keep what is on screen; the next refresh tries again
      console.error('Error fetching weather history:', err)
    }
    setLoading(false)
  }

  if (loading) {
    return <div className="weather-chart-loading">Loading weather data...</div>
  }

  if (weatherHistory.length === 0) {
    return null
  }

  const CustomTooltip = ({ active, payload }) => {
    if (active && payload && payload.length) {
      return (
        <div className="weather-tooltip">
          <p className="time">{payload[0].payload.time}</p>
          <p className="temp">Temp: {payload.find(p => p.dataKey === 'temp')?.value?.toFixed(1)}°F</p>
          <p className="snow">Snow: {payload.find(p => p.dataKey === 'snow')?.value?.toFixed(1)}"</p>
          <p className="depth">Depth: {payload.find(p => p.dataKey === 'depth')?.value?.toFixed(0)}"</p>
        </div>
      )
    }
    return null
  }

  return (
    <div className="weather-chart-container">
      <div className="weather-chart-header">
        <div className="chart-title-row">
          <h2>Snow Report - Stevens Pass Base</h2>
          <div className="time-range-selector">
            <button
              className={timeRange === 24 ? 'active' : ''}
              onClick={() => onTimeRangeChange(24)}
            >
              24 Hours
            </button>
            <button
              className={timeRange === 168 ? 'active' : ''}
              onClick={() => onTimeRangeChange(168)}
            >
              7 Days
            </button>
            <button
              className={timeRange === 720 ? 'active' : ''}
              onClick={() => onTimeRangeChange(720)}
            >
              30 Days
            </button>
          </div>
        </div>
        {stats && (
          <div className="weather-stats">
            <div className="stat">
              <span className="stat-label">Since 4pm:</span>
              <span className="stat-value">
                {stats.since4pm.toFixed(1)}"
              </span>
            </div>
            {stats.rainSince4pm > 0 && (
              <div className="stat">
                <span className="stat-label">Rain since 4pm:</span>
                <span className="stat-value">{stats.rainSince4pm.toFixed(2)}"</span>
              </div>
            )}
            <div className="stat">
              <span className="stat-label">24h:</span>
              <span className="stat-value">{stats.last24h.toFixed(1)}"</span>
            </div>
            <div className="stat">
              <span className="stat-label">3d:</span>
              <span className="stat-value">{stats.last3d.toFixed(1)}"</span>
            </div>
            <div className="stat">
              <span className="stat-label">7d:</span>
              <span className="stat-value">{stats.last7d.toFixed(1)}"</span>
            </div>
            <div className="stat">
              <span className="stat-label">Depth:</span>
              <span className="stat-value">{stats.currentDepth?.toFixed(0)}"</span>
            </div>
            <div className="stat">
              <span className="stat-label">Temp:</span>
              <span className="stat-value">{stats.currentTemp?.toFixed(1)}°F</span>
            </div>
            {stats.currentAsOf && (
              <div className="stat">
                <span className="stat-label">As of:</span>
                <span className="stat-value stat-as-of">{stats.currentAsOf}</span>
              </div>
            )}
          </div>
        )}
      </div>

      <ResponsiveContainer width="100%" height={300}>
        <ComposedChart data={weatherHistory} margin={{ top: 20, right: 20, left: 0, bottom: 20 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="#e2e8f0" />
          <XAxis
            dataKey="time"
            tick={{ fontSize: 12 }}
            interval="preserveStartEnd"
          />
          <YAxis
            yAxisId="temp"
            orientation="left"
            label={{ value: 'Temperature (°F)', angle: -90, position: 'insideLeft', style: { textAnchor: 'middle' } }}
            domain={tempDomain}
            allowDecimals={false}
            tickFormatter={formatDegrees}
          />
          <YAxis
            yAxisId="snow"
            orientation="right"
            width={70}
            label={{ value: 'Snow Accum (inches)', angle: 90, position: 'insideRight', style: { textAnchor: 'middle' } }}
            domain={[0, 'auto']}
          />
          <Tooltip content={<CustomTooltip />} />
          <Legend />

          {/* Freezing line at 32°F */}
          <ReferenceLine
            yAxisId="temp"
            y={32}
            stroke="#3b82f6"
            strokeDasharray="3 3"
            label={{ value: '32°F (Freezing)', position: 'insideBottomRight', fill: '#3b82f6', fontSize: 11 }}
          />

          {/* Temperature line (red, like LP) */}
          <Line
            yAxisId="temp"
            type="monotone"
            dataKey="temp"
            stroke="#dc2626"
            strokeWidth={2}
            dot={false}
            name="Temperature"
          />

          {/* Snow accumulation bars (blue, like LP) */}
          <Bar
            yAxisId="snow"
            dataKey="snow"
            fill="#60a5fa"
            name="Snow Accum"
          />
        </ComposedChart>
      </ResponsiveContainer>

      <div className="weather-chart-note">
        * Data from SNOTEL 791 weather station (3,940 ft). Updates every 15 minutes. Snow accumulation resets daily at 4pm (lifts closure).
        New snow is an estimate from the station's precipitation gauge at 10 to 1; the resort's own report can differ.
      </div>
    </div>
  )
}

export default WeatherChart
