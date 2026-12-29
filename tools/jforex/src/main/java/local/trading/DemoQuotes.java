package local.trading;

import com.dukascopy.api.*;
import com.dukascopy.api.system.ClientFactory;
import com.dukascopy.api.system.IClient;
import java.io.BufferedWriter;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.time.LocalDate;
import java.time.ZoneId;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

public final class DemoQuotes implements IStrategy {
    private static final String DEMO_URL = "https://platform.dukascopy.com/demo_3/jforex_3.jnlp";
    private static final Map<Instrument, String> MARKETS = Map.of(
        Instrument.USA500IDXUSD, "US500", Instrument.JPNIDXJPY, "JP225",
        Instrument.XAUUSD, "XAUUSD", Instrument.USDJPY, "USDJPY");
    private static final ZoneId NY = ZoneId.of("America/New_York");

    private final BufferedWriter output;
    private IHistory history;
    private LocalDate nextDay;
    private boolean sessionEnded;
    private final ScheduledExecutorService backfill = Executors.newSingleThreadScheduledExecutor(r -> {
        Thread thread = new Thread(r, "jforex-bar-history");
        thread.setDaemon(true);
        return thread;
    });

    private DemoQuotes(BufferedWriter output, LocalDate nextDay) {
        this.output = output;
        this.nextDay = nextDay;
    }

    private synchronized void emit(String row) throws JFException {
        if (sessionEnded) return;
        try {
            output.write(row);
            output.newLine();
            output.flush();
        } catch (IOException error) {
            throw new JFException("Unable to publish quote bridge event");
        }
    }

    @Override public synchronized void onStart(IContext context) throws JFException {
        if (sessionEnded) return;
        history = context.getHistory();
        emit("session," + System.currentTimeMillis());
        backfill.scheduleWithFixedDelay(() -> {
            try {
                completeDays(Instant.now());
            } catch (Exception error) {
                System.err.println("JForex New York history is temporarily unavailable: "
                    + error.getClass().getSimpleName());
            }
        }, 0, 15, TimeUnit.SECONDS);
    }

    static long cutoff(LocalDate day) {
        return day.atTime(17, 0).atZone(NY).toInstant().toEpochMilli();
    }

    private void completeDays(Instant now) throws JFException {
        // Label each session by its closing date. Never assume a fixed UTC offset.
        while (cutoff(nextDay) + 60_000 <= now.toEpochMilli()) {
            LocalDate day = nextDay;
            long start = cutoff(day.minusDays(1));
            long end = cutoff(day);
            if (day.getDayOfWeek().getValue() <= 5) {
                var records = new java.util.ArrayList<String>();
                for (var market : MARKETS.entrySet()) {
                    if (market.getKey().equals(Instrument.USDJPY)) continue;
                    List<IBar> bars = history.getBars(market.getKey(), Period.ONE_MIN, OfferSide.BID,
                        Filter.NO_FILTER, start, end - 60_000).stream()
                        .filter(b -> b.getTime() >= start && b.getTime() < end)
                        .filter(b -> b.getVolume() > 0 || b.getHigh() > b.getLow()).toList();
                    if (bars.isEmpty()) {
                        // Do not mark a delayed history response as a completed trading day.
                        if (day.getDayOfYear() == 1 || (day.getMonthValue() == 12 && day.getDayOfMonth() == 25))
                            continue;
                        throw new JFException("Missing New York session for " + market.getValue() + " " + day);
                    }
                    double high = bars.stream().mapToDouble(IBar::getHigh).max().orElseThrow();
                    double low = bars.stream().mapToDouble(IBar::getLow).min().orElseThrow();
                    records.add("ny_bar," + market.getValue() + "," + day + "," + bars.get(0).getOpen()
                        + "," + high + "," + low + "," + bars.get(bars.size() - 1).getClose());
                }
                long jpyTime = end - 60_000;
                List<IBar> prior = history.getBars(Instrument.USDJPY, Period.ONE_MIN, OfferSide.BID,
                    Filter.WEEKENDS, jpyTime, jpyTime);
                if (!prior.isEmpty() && prior.get(0).getTime() == jpyTime) {
                    records.add("jpy," + day.plusDays(1) + "," + (1.0 / prior.get(0).getClose()));
                }
                for (String record : records) emit(record);
            }
            emit("ny_complete," + day);
            nextDay = day.plusDays(1);
        }
    }

    @Override public void onTick(Instrument instrument, ITick tick) throws JFException {
        String symbol = MARKETS.get(instrument);
        if (symbol == null) return;
        long now = System.currentTimeMillis();
        emit("tick," + symbol + "," + tick.getTime() + "," + now + "," + tick.getBid() + "," + tick.getAsk());
    }

    @Override public void onBar(Instrument i, Period p, IBar ask, IBar bid) { }
    @Override public void onMessage(IMessage m) { }
    @Override public void onAccount(IAccount a) { }
    @Override public void onStop() throws JFException {
        endSession();
    }

    private synchronized void endSession() throws JFException {
        if (sessionEnded) return;
        try {
            emit("gap," + System.currentTimeMillis());
        } finally {
            sessionEnded = true;
            backfill.shutdownNow();
        }
    }

    public static void main(String[] args) {
        int status = 1;
        try {
            run(args);
            status = 0;
        } catch (Exception error) {
            System.err.println("JForex quote bridge stopped: " + error.getClass().getSimpleName());
        } finally {
            // Maven's exec:java shares this JVM. SDK threads can survive a
            // server disconnect, so exit explicitly to let systemd restart it.
            System.exit(status);
        }
    }

    private static void run(String[] args) throws Exception {
        if (args.length != 2) throw new IllegalArgumentException("Expected feed path and history start date");
        String username = System.getenv("DUKASCOPY_DEMO_USER");
        String password = System.getenv("DUKASCOPY_DEMO_PASSWORD");
        if (username == null || username.isBlank() || password == null || password.isBlank()) {
            throw new IllegalArgumentException("Set the JForex demo login locally");
        }
        Path path = Path.of(args[0]).toAbsolutePath();
        Files.createDirectories(path.getParent());
        IClient client = ClientFactory.getDefaultInstance();
        client.setCacheDirectory(Files.createDirectories(path.getParent().resolve("jforex-cache")).toFile());
        client.connect(DEMO_URL, username, password);
        for (int i = 0; i < 30 && !client.isConnected(); i++) Thread.sleep(1000);
        if (!client.isConnected()) throw new IllegalStateException("JForex demo did not connect");
        client.setSubscribedInstruments(MARKETS.keySet());
        try (var out = Files.newBufferedWriter(path, StandardOpenOption.CREATE, StandardOpenOption.APPEND)) {
            var bridge = new DemoQuotes(out, LocalDate.parse(args[1]));
            long id = client.startStrategy(bridge);
            try {
                Thread.sleep(1000);
                while (client.isConnected() && client.getStartedStrategies().containsKey(id)) {
                    Thread.sleep(500);
                }
            } finally {
                bridge.endSession();
                if (client.getStartedStrategies().containsKey(id)) client.stopStrategy(id);
                if (client.isConnected()) client.disconnect();
            }
        }
    }
}
