// Illustration to adapt: choose the draft depth that maximizes accepted tokens per verification cost.
#include <algorithm>
#include <cmath>

struct depth_controller {
    int   d_min = 1;
    int   d_max = 3;
    float cost  = 0.25f;     // marginal cost of one more drafted row, in decode steps
    float alpha = 0.3f;
    float acceptance = 0.6f; // exponential estimate of accepted / drafted

    int depth() const {
        int best = d_min;
        double best_value = -1.0;
        for (int d = d_min; d <= d_max; ++d) {
            double expected = 1.0; // guaranteed target token (bonus or correction)
            for (int i = 1; i <= d; ++i) expected += std::pow((double) acceptance, i);
            const double value = expected / (1.0 + (double) cost * d);
            if (value > best_value + 1e-12) { best = d; best_value = value; }
        }
        return best;
    }

    void observe(int drafted, int accepted) {
        if (drafted <= 0) return;
        const float seen = (float) accepted / (float) drafted;
        acceptance = std::min(0.99f, std::max(0.01f, (1.0f - alpha) * acceptance + alpha * seen));
    }
};
