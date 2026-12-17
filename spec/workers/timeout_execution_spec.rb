#  SPDX-License-Identifier: BSD-2-Clause
#
#  slack_bot_spec.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2023 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

describe TimeoutExecution do
  let(:timeout_execution) { described_class.instance }
  let(:finished_instance) { Github::PlanExecution::Finished.new({}) }

  before do
    allow(Github::PlanExecution::Finished).to receive(:new).and_return(finished_instance)
  end

  context 'when timeout is called, but still running' do
    let(:check_suite) { create(:check_suite) }

    before do
      allow(CheckSuite).to receive(:find).and_return(check_suite)
      allow(check_suite).to receive(:finished?).and_return(true)
    end

    it 'calls timeout job' do
      expect(described_class.timeout(check_suite.id)).to be_falsey
    end
  end

  context 'when timeout is called and rescheduled' do
    let(:check_suite) { create(:check_suite) }

    before do
      allow(CheckSuite).to receive(:find).and_return(check_suite)
      allow(check_suite).to receive(:finished?).and_return(false)
      allow(check_suite).to receive(:last_job_updated_at_timer).and_return(Time.now.utc + 3.hours)
      allow(TimeoutExecution).to receive_message_chain(:delay, :timeout).and_return(true)
    end

    it 'calls timeout job' do
      expect(described_class.timeout(check_suite.id)).to be_falsey
    end
  end

  context 'when timeout is called, last update in 2 hour ago' do
    let(:check_suite) { create(:check_suite) }

    before do
      allow(CheckSuite).to receive(:find).and_return(check_suite)
      allow(check_suite).to receive(:finished?).and_return(false, true)
      allow(check_suite).to receive(:last_job_updated_at_timer).and_return(Time.now.utc - 3.hours)
    end

    it 'calls timeout job' do
      expect(described_class.timeout(check_suite.id)).to be_falsey
    end
  end

  context 'when timeout is called, last update in 2 hour ago and timeout is called' do
    let(:check_suite) { create(:check_suite) }

    before do
      allow(CheckSuite).to receive(:find).and_return(check_suite)
      allow(check_suite).to receive(:finished?).and_return(false, false)
      allow(check_suite).to receive(:last_job_updated_at_timer).and_return(Time.now.utc + 3.hours,
                                                                           Time.now.utc - 3.hour)
      allow(finished_instance).to receive(:finished).and_return([200, 'Finished'])
      allow(TimeoutExecution).to receive_message_chain(:delay, :timeout)
    end

    it 'calls timeout job' do
      expect(described_class.timeout(check_suite.id)).to be_falsey
    end
  end
end

describe TimeoutExecution, 'suite without CI jobs' do
  let(:check_suite) { create(:check_suite) }

  before do
    allow(TimeoutExecution).to receive_message_chain(:delay, :timeout)
  end

  it 'falls back to the check suite update time' do
    allow(CheckSuite).to receive(:find).and_return(check_suite)
    allow(check_suite).to receive(:finished?).and_return(false)

    expect { described_class.timeout(check_suite.id) }.not_to raise_error
  end
end

describe TimeoutExecution, 'forced close' do
  let(:check_suite) { create(:check_suite, :with_in_progress) }
  let(:finished_instance) { instance_double(Github::PlanExecution::Finished) }
  let(:delayed) { double('delayed', timeout: nil) }

  before do
    check_suite.ci_jobs.update_all(updated_at: 3.hours.ago)
    allow(Github::PlanExecution::Finished).to receive(:new).and_return(finished_instance)
    allow(TimeoutExecution).to receive(:delay).and_return(delayed)
  end

  context 'when it closes the execution' do
    before do
      allow(finished_instance).to receive(:finished) do
        check_suite.stages.update_all(status: Stage.statuses[:failure])
        [200, 'Finished']
      end
    end

    it 'ends the chain' do
      expect(described_class.timeout(check_suite.id)).to eq([200, 'Finished'])
      expect(TimeoutExecution).not_to have_received(:delay)
    end
  end

  context 'when the execution is still open afterwards' do
    before { allow(finished_instance).to receive(:finished).and_return([200, 'Finished']) }

    it 'runs again later' do
      described_class.timeout(check_suite.id)

      expect(delayed).to have_received(:timeout).with(check_suite.id)
    end

    it 'gives up on an execution older than MAX_AGE' do
      check_suite.update(created_at: 8.days.ago)

      described_class.timeout(check_suite.id)

      expect(TimeoutExecution).not_to have_received(:delay)
    end
  end

  context 'when it raises' do
    before { allow(finished_instance).to receive(:finished).and_raise(Octokit::ServerError) }

    it 'keeps the chain alive instead of failing the job' do
      expect(described_class.timeout(check_suite.id)).to be_nil

      expect(delayed).to have_received(:timeout).with(check_suite.id)
    end
  end
end
